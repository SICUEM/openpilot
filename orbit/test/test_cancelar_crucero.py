"""«Cancelar crucero» desde la app suelta el crucero de verdad (verbo cruise_button).

Antes solo ponia CC.cruiseControl.cancel medio segundo. Ese aviso es para el crucero de
serie del coche: con el longitudinal de openpilot (los dos Tucson de la flota) nadie lo lee,
el coche seguia acelerando y frenando solo, y el comma contestaba `applied`.

Aqui corre el SelfdriveD REAL con los CarParams reales de cada coche. Lo unico simulado son
los mensajes de los demas procesos, puestos en sano para que no haya otro motivo de soltar.
"""
import json
import time
from types import SimpleNamespace

import pytest

from openpilot.cereal import custom, log, messaging
from opendbc.car import gen_empty_fingerprint
from opendbc.car.structs import car
from opendbc.car.hyundai.interface import CarInterface as Hyundai
from opendbc.car.hyundai.values import CAR as HYUNDAI
from opendbc.car.toyota.interface import CarInterface as Toyota
from opendbc.car.toyota.values import CAR as TOYOTA
from openpilot.common.params import Params
from openpilot.orbit.command_router import CommandRouter
from openpilot.orbit.command_spec import Mode, Phase, get_spec
from openpilot.selfdrive.selfdrived import selfdrived
from openpilot.selfdrive.selfdrived.selfdrived import EventName, SelfdriveD, State

MadsState = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState
AudibleAlert = car.CarControl.HUDControl.AudibleAlert

TUCSON = (Hyundai, HYUNDAI.HYUNDAI_TUCSON_4TH_GEN)      # longitudinal de openpilot
COROLLA = (Toyota, TOYOTA.TOYOTA_COROLLA_TSS2)          # el crucero lo lleva el coche (pcmCruise)


def _coche(crucero_del_coche):
  cs = car.CarState.new_message(canValid=True, vEgo=25., gearShifter="drive")
  cs.cruiseState.available = True
  cs.cruiseState.enabled = crucero_del_coche
  return cs.as_reader()


def _mensaje(servicio, **campos):
  m = messaging.new_message(servicio)
  for k, v in campos.items():
    setattr(getattr(m, servicio), k, v)
  return getattr(m.as_reader(), servicio)


def _enganchado(coche, mads):
  """SelfdriveD conduciendo, sin ningun otro evento que lo suelte."""
  Params().put_bool("Mads", mads, True)
  interfaz, modelo = coche
  args = (modelo, gen_empty_fingerprint(), [], True, False, False)
  CP = interfaz.get_params(*args)
  s = SelfdriveD(CP, interfaz.get_params_sp(CP, *args))
  s.sm.data.update({
    "deviceState": _mensaje("deviceState", freeSpacePercent=80),
    "extrinsicsCalibration": _mensaje("extrinsicsCalibration", calStatus=log.ExtrinsicsCalibration.Status.calibrated),
    "deviceMotion": _mensaje("deviceMotion", posenetOK=True, inputsOK=True),
    "vehicleParameters": _mensaje("vehicleParameters", valid=True),
  })
  s.sm.valid = s.sm.alive = s.sm.freq_ok = dict.fromkeys(s.sm.services, True)

  def update(timeout=0):
    s.sm.frame += 1
  s.sm.update = update
  s.startup_event, s.initialized = None, True
  s.CS_prev = _coche(CP.pcmCruise)     # sin carState nuevo, data_sample repite el anterior
  s.state_machine.state, s.enabled, s.active = State.enabled, True, True
  if mads:
    s.mads.state_machine.state, s.mads.enabled, s.mads.active = MadsState.enabled, True, True
  s.step()
  assert s.state_machine.state == State.enabled, s.events.names
  return s


def _params_thread(s):
  """UNA vuelta del hilo de params, el de verdad."""
  vueltas = iter((False, True))
  s.params_thread(SimpleNamespace(is_set=lambda: next(vueltas)))


def _pedir(s):
  s.params.put_bool("OrbitCruiseCancel", True, True)      # lo que hace el handler del verbo
  _params_thread(s)
  assert not s.params.get_bool("OrbitCruiseCancel"), "se consume: si no, soltaria el siguiente enganche"


def _espera_al_disco(s):
  """put() escribe en otro hilo y en orden: cuando se lee esta marca, lo anterior ya esta."""
  marca = str(time.monotonic())
  for i in range(10_000):
    if i % 100 == 0:                                       # si su hilo justo acababa, no la recoge
      s.params.put("OrbitLastPublish", marca)
    if s.params.get("OrbitLastPublish") == marca:
      return
    time.sleep(0.002)
  raise AssertionError("el disco no contesta")


def _veredicto(s):
  """Lo que el router encontraria tras otra vuelta del hilo de params, o None."""
  _params_thread(s)
  _espera_al_disco(s)
  crudo = s.params.get("OrbitCmdResult")
  s.params.remove("OrbitCmdResult")
  return json.loads(crudo) if crudo else None


@pytest.mark.parametrize("coche", [TUCSON, COROLLA])
@pytest.mark.parametrize("mads", [False, True])
def test_suelta_la_velocidad_y_deja_la_direccion_como_el_boton_del_volante(coche, mads):
  s = _enganchado(coche, mads)
  _pedir(s)
  s.step()
  assert not s.enabled
  assert s.mads.enabled is mads, "con MADS la direccion sigue, igual que al cancelar en el volante"
  for _ in range(20):
    s.step()
  assert not s.enabled


@pytest.mark.parametrize("mads", [False, True])
def test_el_conductor_se_entera(mads):
  """No lo ha pulsado el: suena siempre, y con MADS (la direccion sigue) ademas se lee."""
  s = _enganchado(TUCSON, mads)
  _pedir(s)
  s.step()
  assert EventName.buttonCancel in s.events.names, "queda en onroadEvents, que es lo que se registra"
  assert (custom.OnroadEventSP.EventName.manualLongitudinalRequired in s.events_sp.names) is mads
  assert s.AM.current_alert.audible_alert == AudibleAlert.disengage
  sonidos, textos = 0, set()
  for _ in range(100):
    s.step()
    sonidos += EventName.buttonCancel in s.events.names
    textos.add(s.AM.current_alert.alert_text_2)
  assert sonidos == 0, "un solo aviso, no uno por ciclo"
  assert ("Manual Speed Control Required" in textos) is mads


def test_applied_solo_cuando_ha_soltado():
  s = _enganchado(TUCSON, True)
  _pedir(s)
  assert _veredicto(s) is None, "step() aun no ha soltado"
  s.step()
  v = _veredicto(s)
  assert (v["verb"], v["phase"], v["reason"]) == ("cruise_button", Phase.APPLIED, "OK")
  assert _veredicto(s) is None, "un veredicto por orden"


def test_con_el_crucero_del_coche_espera_a_que_el_coche_lo_suelte():
  s = _enganchado(COROLLA, False)
  _pedir(s)
  s.step()
  assert not s.enabled and _veredicto(s) is None, "openpilot ha soltado, el coche todavia no"
  s.CS_prev = _coche(False)
  s.step()
  assert _veredicto(s)["phase"] == Phase.APPLIED


def test_un_veredicto_tardio_no_cierra_la_orden_siguiente(monkeypatch):
  """Va sin id y el router lo casa por verbo: pasado el plazo (NO_RESULT) ya no se escribe."""
  ttl_s = get_spec("cruise_button").ttl_ms / 1000.
  assert selfdrived.ORBIT_CANCELAR_PLAZO_S + 1. < ttl_s + CommandRouter.MARGEN_RESULTADO_S
  s = _enganchado(COROLLA, False)
  _pedir(s)
  s.step()
  reloj = time.monotonic() + 60.
  monkeypatch.setattr(selfdrived, "time", SimpleNamespace(monotonic=lambda: reloj, sleep=lambda _: None))
  s.CS_prev = _coche(False)
  s.step()
  assert _veredicto(s) is None


def test_no_pisa_el_veredicto_de_otro_proceso():
  s = _enganchado(TUCSON, False)
  _pedir(s)
  s.step()
  s.params.put("OrbitCmdResult", '{"verb":"lane_change"}', True)
  _params_thread(s)
  assert json.loads(s.params.get("OrbitCmdResult"))["verb"] == "lane_change"
  s.params.remove("OrbitCmdResult")
  assert _veredicto(s)["verb"] == "cruise_button", "sale en cuanto queda hueco"


def test_de_la_app_al_coche_y_vuelta():
  """Orden v2 -> router y handler reales -> selfdrived real -> ACK."""
  from openpilot.orbit.command_spec import ahora_epoch_ms
  from openpilot.orbit.test.test_cierre_por_consumidor import _router_lee
  from openpilot.orbit.test.test_mando_v1_por_router import V2, _acks, _comandos, _entregar
  assert get_spec("cruise_button").cierra_consumidor is True

  s = _enganchado(TUCSON, True)
  c = _comandos(modo=Mode.COPILOT, verde=True)
  c.params = c.router._params_res = s.params              # el mismo disco para los dos
  assert _entregar(c, V2, json.dumps({
    "v": 2, "id": "cc-1", "seq": 1, "verb": "cruise_button", "args": {"button": "cancel"},
    "ts_ms": ahora_epoch_ms(), "ttl_ms": 2000, "mode": "copiloto", "actor": {"user_id": 1, "via": "api"},
  })) == 1
  assert _acks(c)[-1][0] == Phase.EXECUTING, "con el coche aun conduciendo no se puede decir `applied`"

  _params_thread(s)
  s.step()
  assert not s.enabled
  _params_thread(s)
  _espera_al_disco(s)
  _router_lee(c.router)
  assert _acks(c)[-1] == (Phase.APPLIED, "OK")
