"""Modos de volante y deceleracion asistida sobre el Controls REAL (controlsd).

Corre state_control() con CarParams reales. Solo se simulan los mensajes de los demas
procesos y el reloj del mando (_orbit_poll), para poder vencer los deadman sin esperar.
"""
import json
import math
import time

import pytest

from opendbc.car import gen_empty_fingerprint
from opendbc.car.toyota.interface import CarInterface as Toyota
from opendbc.car.toyota.values import CAR as TOYOTA
from opendbc.car.volkswagen.interface import CarInterface as VW
from opendbc.car.volkswagen.values import CAR as VOLKSWAGEN
from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.orbit.command_spec import Gate, Mode
from openpilot.orbit.orbit_control_ultra_simple import OrbitAuthority
from openpilot.selfdrive.car.helpers import convert_to_capnp
from openpilot.selfdrive.controls import controlsd
from openpilot.selfdrive.controls.controlsd import Controls

GATES = sum(int(g) for g in Gate)
COROLLA = (Toyota, TOYOTA.TOYOTA_COROLLA_TSS2)
ID4 = (VW, VOLKSWAGEN.VOLKSWAGEN_ID4_MK1)   # openpilot 1.0: direccion por curvatura


def _msg(servicio, **campos):
  m = messaging.new_message(servicio)
  for k, v in campos.items():
    o = getattr(m, servicio)
    *ruta, hoja = k.split("__")
    for r in ruta:
      o = getattr(o, r)
    setattr(o, hoja, v)
  return getattr(m.as_reader(), servicio)


def _controls(coche=COROLLA, long_op=True):
  interfaz, modelo = coche
  p = Params()
  args = (modelo, gen_empty_fingerprint(), [], True, False, False)
  CP = interfaz.get_params(*args)
  CP_SP = interfaz.get_params_sp(CP, *args)
  CP.openpilotLongitudinalControl = long_op
  p.put("CarParams", CP.to_bytes(), True)
  p.put("CarParamsSP", convert_to_capnp(CP_SP).to_bytes(), True)
  c = Controls()
  c.sm.data.update({
    "carState": _msg("carState", vEgo=20., canValid=True),
    "vehicleParameters": _msg("vehicleParameters", stiffnessFactor=1., steerRatio=15.),
    "selfdriveState": _msg("selfdriveState", enabled=True, active=True),
    "modelV2": _msg("modelV2", action__desiredCurvature=0.002),
  })
  c.sm.valid = {**c.sm.valid, "lateralManeuverPlan": False}
  c.ahora, c.aut = 1000., OrbitAuthority()

  def poll():
    c._orbit_now_mono, c._orbit_auth = c.ahora, c.aut
  c._orbit_poll = poll
  return c


@pytest.fixture
def hacer():
  vivos = []

  def f(*a, **kw):
    vivos.append(_controls(*a, **kw))
    return vivos[-1]
  yield f
  for c in vivos:
    c._pwrite_stop.set()
    c._pwrite_thread.join(2)


def _ciclo(c, n=1, **params):
  """n ciclos de 10 ms; los params se ponen antes y se invalida la cache de lectura."""
  for k, v in params.items():
    (c.params.put_bool if isinstance(v, bool) else c.params.put)(k, v, block=True)
  c._param_read_cache.clear()
  for _ in range(n):
    c.ahora += 0.01
    CC, _log = c.state_control()
  assert CC.latActive
  return CC.actuators


def _base(c):
  """Torque de Comma en el mismo ciclo, antes del selector."""
  return float(c._pwrite_pending.get("CommaSteerTorque", ("", "nan"))[1])


def test_modo_comma_no_toca_nada(hacer):
  a, b = hacer(), hacer()
  b._orbit_log_motivo = lambda *_: None
  x, y = _ciclo(a, 20, SteerTorqueMode=0), _ciclo(b, 20)
  assert math.isfinite(x.torque) and x.torque != 0. and x.torque == y.torque and x.curvature == y.curvature


def test_modo_jetson_sin_autorizar_conduce_comma(hacer):
  ref = _ciclo(hacer(), 5, SteerTorqueMode=0).torque
  act = _ciclo(hacer(), 5, SteerTorqueMode=1, JetsonTorque="0.9", JetsonTorqueTimestamp="1.0")
  assert act.torque == ref != pytest.approx(0.9)
  assert _ciclo(hacer(), 5, SteerTorqueMode=2).torque == ref


@pytest.mark.parametrize("crudo,esperado", [("0.4", 0.4), ("-0.4", -0.4), ("37.5", 1.), ("nan", 0.), ("0.01", 0.), ("x", 0.)])
def test_modo_jetson_aplica_su_torque_saneado(hacer, crudo, esperado):
  act = _ciclo(hacer(), SteerTorqueMode=1, OrbitSteerModeLocal=True, JetsonTorque=crudo, JetsonTorqueTimestamp="1.0")
  assert act.torque == pytest.approx(esperado)


def test_modo_jetson_callada_mas_de_un_segundo_suelta_el_volante(hacer):
  c = hacer()
  assert _ciclo(c, SteerTorqueMode=1, OrbitSteerModeLocal=True, JetsonTorque="0.4", JetsonTorqueTimestamp="1.0").torque == pytest.approx(0.4)
  c.ahora += 1.5
  assert _ciclo(c).torque == 0.
  assert _ciclo(c, JetsonTorqueTimestamp="2.0").torque == pytest.approx(0.4), "vuelve al hablar de nuevo"


def test_modo_test_max_autorizado(hacer):
  assert _ciclo(hacer(), SteerTorqueMode=2, OrbitSteerModeLocal=True).torque == -1.


def _obstaculo(intensidad, sello="1.0"):
  return {"JetsonObstaclePulse": json.dumps({"obstacle": intensidad != 0., "intensity": intensidad}), "JetsonObstacleTimestamp": sello}


def test_modo_mixto_sin_obstaculo_conduce_comma_y_con_el_esquiva_por_torque(hacer):
  ref = _ciclo(hacer(), 5, SteerTorqueMode=0).torque
  c = hacer()
  assert _ciclo(c, 5, SteerTorqueMode=3, JetsonObstacleApplyTarget="torque").torque == ref
  assert _ciclo(c, **_obstaculo(-0.6)).torque == pytest.approx(-0.6)
  assert _ciclo(c, **_obstaculo(0., "2.0")).torque != pytest.approx(-0.6)


@pytest.mark.parametrize("coche", [COROLLA, ID4])
def test_modo_mixto_esquiva_por_curvatura_tambien_en_los_coches_nuevos(hacer, coche):
  c = hacer(coche)
  act = _ciclo(c, SteerTorqueMode=3, JetsonObstacleApplyTarget="curvature", **_obstaculo(0.5))
  assert abs(act.curvature) == pytest.approx(0.015, rel=1e-3) and c._obstacle_pulse_state.active


def test_modo_mixto_deadman(hacer, monkeypatch):
  c = hacer()
  _ciclo(c, SteerTorqueMode=3, JetsonObstacleApplyTarget="torque", **_obstaculo(-0.6))
  real = time.monotonic()
  monkeypatch.setattr(controlsd.time, "monotonic", lambda: real + 5.)
  assert _ciclo(c).torque != pytest.approx(-0.6) and not c._obstacle_pulse_state.active


def test_coche_por_curvatura_usa_la_salida_de_su_controlador(hacer):
  c = hacer(ID4)
  act = _ciclo(c, 30)
  assert act.steeringAngleDeg == 0. and act.curvature != 0. and act.torque == 0.


def _decel(**kw):
  return OrbitAuthority(**{**dict(fresh=True, mode=Mode.MANEUVER, gates=GATES, active_verb="assisted_decel",
                                  deadline_mono=2000., clock_synced=True), **kw})


def test_deceleracion_asistida_con_rampa_techo_y_caducidad(hacer):
  c = hacer()
  c.aut = _decel()
  base = _ciclo(c, 1).accel
  acc = [_ciclo(c, 1, brutebreak_active=True, brutebreak_intensidad=-9.).accel]
  acc += [_ciclo(c).accel for _ in range(120)]
  assert all(b >= a - 0.026 for a, b in zip([base, *acc], acc, strict=False)), "rampa de jerk"
  assert min(acc) == pytest.approx(-2.5), "en via publica nunca mas de 2,5 m/s2"
  c.ahora += 1.
  assert _ciclo(c).accel > -1., "el hold propio de 1,5 s vence y vuelve a neutro"


@pytest.mark.parametrize("aut", [OrbitAuthority(), _decel(deadline_mono=1.), _decel(mode=Mode.COPILOT), _decel(gates=0)])
def test_sin_autoridad_el_flag_de_frenada_no_frena(hacer, aut):
  c = hacer()
  ref = _ciclo(c, 2).accel
  c.aut = aut
  assert _ciclo(c, 5, brutebreak_active=True, brutebreak_intensidad=-9.).accel == pytest.approx(ref, abs=0.05)


@pytest.mark.parametrize("kph,banco,mueve", [(15., True, True), (15., False, False), (40., True, False)])
def test_pulso_de_direccion_solo_en_banco_y_despacio(hacer, kph, banco, mueve):
  from openpilot.orbit import orbit_steering_pulse as osp
  c = hacer()
  c.sm.data["carState"] = _msg("carState", vEgo=kph / 3.6, canValid=True)
  c.aut = OrbitAuthority(fresh=True, mode=Mode.BENCH, gates=GATES, active_verb="steering_pulse", deadline_mono=2000.,
                         bench_armed=banco, bench_expiry_mono=2000., clock_synced=True)
  _ciclo(c, 50)
  osp.set_steering_pulse("right")
  act = _ciclo(c)
  assert (act.curvature != pytest.approx(c.desired_curvature, abs=1e-7)) == mueve


def test_el_mando_lee_de_verdad_el_plano_de_estado():
  """Un import roto en OrbitCommandLink no da error: deja el coche sin mando remoto en silencio."""
  from openpilot.orbit.orbit_control_ultra_simple import OrbitCommandLink
  pm, link = messaging.PubMaster(["orbitCommandState"]), OrbitCommandLink()
  link.poll()
  assert not link._roto
  fin = time.monotonic() + 5.
  while time.monotonic() < fin:
    m = messaging.new_message("orbitCommandState", valid=True)
    m.orbitCommandState.cmdId, m.orbitCommandState.deadlineMono = "x-1", 123.
    pm.send("orbitCommandState", m)
    time.sleep(0.02)
    a = link.poll()
    if a.fresh:
      break
  assert a.fresh and a.cmd_id == "x-1" and a.deadline_mono == 123.
