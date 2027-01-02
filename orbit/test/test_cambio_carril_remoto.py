"""El cambio de carril remoto sobre la maquina de estados REAL de openpilot 1.0.

La 1.0 quito laneChangeFinishing: sin intermitente, una maniobra completada acaba en `off`,
igual que una cortada. El ACK tiene que distinguirlas.
"""
import json

import pytest

from opendbc.car.structs import car
from openpilot.cereal import log
from openpilot.common.params import Params
from openpilot.common.realtime import DT_MDL
from openpilot.orbit.command_spec import Gate, Mode
from openpilot.orbit.orbit_control_ultra_simple import OrbitAuthority
from openpilot.selfdrive.controls.lib.desire_helper import DesireHelper, LANE_CHANGE_TIME_MAX

Estado = log.LaneChangeState
GATES = sum(int(g) for g in Gate)


def _cs(**kw):
  return car.CarState.new_message(**{"vEgo": 25., "gearShifter": "drive", **kw}).as_reader()


@pytest.fixture
def dh(monkeypatch):
  Params().put("AutoLaneChangeTimer", 0, True)
  h = DesireHelper()
  h.veredictos = []
  aut = OrbitAuthority(fresh=True, mode=Mode.MANEUVER, gates=GATES, active_verb="lane_change", cmd_id="lc-1",
                       deadline_mono=1e12, link_deadline_mono=1e12, clock_synced=True)
  monkeypatch.setattr(h, "_orbit_link", type("L", (), {"poll": staticmethod(lambda: aut)})())
  put = h.params.put

  def espia(k, v, *a, **kw):
    if k == "OrbitCmdResult":
      h.veredictos.append(json.loads(v))
    else:
      put(k, v, *a, **kw)
  monkeypatch.setattr(h.params, "put", espia)
  return h


def _ordenar(h, lado="Left"):
  h.params.put_bool(f"ForceLaneChange{lado}", True, True)
  h._orbit_flags_hasta = 0.


def _cierres(h):
  return [(v["phase"], v["reason"], v["id"]) for v in h.veredictos]


@pytest.mark.parametrize("lado,desire", [("Left", log.Desire.laneChangeLeft), ("Right", log.Desire.laneChangeRight)])
def test_completada_sin_intermitente_cierra_applied(dh, lado, desire):
  _ordenar(dh, lado)
  dh.update(_cs(), True, 0.)
  assert dh.lane_change_state == Estado.laneChangeStarting and dh.desire == desire
  for _ in range(40):
    dh.update(_cs(), True, 0.9)
  assert dh.desire == desire and len(dh.veredictos) == 1
  dh.update(_cs(), True, 0.)
  assert dh.lane_change_state == Estado.off and dh.desire == log.Desire.none
  assert _cierres(dh) == [("executing", "OK", "lc-1"), ("applied", "OK", "lc-1")]
  # una orden = una maniobra: no se repite sola
  for _ in range(40):
    dh.update(_cs(), True, 0.)
  assert dh.lane_change_state == Estado.off and len(dh.veredictos) == 2


def test_perder_el_lateral_a_mitad_cierra_failed(dh):
  _ordenar(dh)
  dh.update(_cs(), True, 0.9)
  dh.update(_cs(), False, 0.9)
  assert dh.desire == log.Desire.none
  assert _cierres(dh)[-1] == ("failed", "GATE_LAT_ACTIVE", "lc-1")


def test_pasarse_de_tiempo_cierra_failed(dh):
  _ordenar(dh)
  for _ in range(int(LANE_CHANGE_TIME_MAX / DT_MDL) + 5):
    dh.update(_cs(), True, 0.9)
  assert _cierres(dh)[-1] == ("failed", "EXPIRED", "lc-1")


def test_tras_una_completada_otra_cortada_no_hereda_el_exito(dh):
  _ordenar(dh)
  for p in [0.9] * 20 + [0.]:
    dh.update(_cs(), True, p)
  _ordenar(dh)
  dh.update(_cs(), True, 0.9)
  dh.update(_cs(), False, 0.9)
  assert [c[0] for c in _cierres(dh)] == ["executing", "applied", "executing", "failed"]


@pytest.mark.parametrize("cs,izq,der,motivo", [
  (dict(leftBlindspot=True), False, False, "GATE_BLINDSPOT"),
  (dict(brakePressed=True), False, False, "GATE_DRIVER_IDLE"),
  (dict(vEgo=5.), False, False, "GATE_SPEED_RANGE"),
  (dict(seatbeltUnlatched=True), False, False, "GATE_DRIVER_PRESENT"),
  ({}, True, False, "GATE_ROAD_EDGE"),
])
def test_bloqueos(dh, cs, izq, der, motivo):
  _ordenar(dh)
  dh.update(_cs(**cs), True, 0., izq, der)
  assert dh.lane_change_state == Estado.off and dh.desire == log.Desire.none
  assert _cierres(dh) == [("rejected", motivo, "lc-1")]


def test_el_borde_del_otro_lado_no_bloquea(dh):
  _ordenar(dh)
  dh.update(_cs(), True, 0., False, True)
  assert dh.lane_change_state == Estado.laneChangeStarting
