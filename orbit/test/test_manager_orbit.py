"""Lo que ORBIT cuelga de manager: hilos supervisados, modo banco y TEST MAX al arrancar.

Corre manager_init() y manager_thread() REALES, sin procesos hijos y con hilos de mentira: aqui
no se abre ninguna conexion MQTT.
"""
import threading
import time

import pytest

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.system.manager import manager


class _Hilo:
  def __init__(self):
    self.vivo, self.parado = False, False

  def start(self):
    self.vivo = True

  def stop(self):
    self.parado = True

  def join(self, timeout=None):
    pass

  def is_alive(self):
    return self.vivo

  def healthy(self):
    return True


@pytest.fixture
def bucle(monkeypatch):
  """manager_thread en un hilo, con deviceState publicado por el test."""
  creados = {"plano": [], "mqtt": []}

  def fabrica(k):
    def f():
      creados[k].append(_Hilo())
      return creados[k][-1]
    return f
  monkeypatch.setattr(manager, "managed_processes", {})
  monkeypatch.setattr(manager, "get_command_plane", fabrica("plano"))
  monkeypatch.setattr(manager, "MQTTEnvioGeneral", fabrica("mqtt"))
  pm = messaging.PubMaster(["deviceState"])
  fin, estado = threading.Event(), {"started": False}

  def publica():
    while not fin.is_set():
      m = messaging.new_message("deviceState", valid=True)
      m.deviceState.started = estado["started"]
      pm.send("deviceState", m)
      time.sleep(0.02)
  hilos = [threading.Thread(target=publica), threading.Thread(target=manager.manager_thread)]
  for h in hilos:
    h.start()
  yield creados, estado
  Params().put_bool("DoShutdown", True, True)
  hilos[1].join(5)
  fin.set()
  hilos[0].join(5)
  assert not hilos[1].is_alive()


def _hasta(cond, s=5.):
  fin = time.monotonic() + s
  while time.monotonic() < fin:
    if cond():
      return True
    time.sleep(0.02)
  return False


def test_arranca_los_hilos_y_resucita_el_que_muere(bucle, monkeypatch):
  creados, _ = bucle
  assert _hasta(lambda: creados["plano"] and creados["mqtt"] and creados["mqtt"][0].vivo)
  creados["mqtt"][0].vivo = False
  time.sleep(0.3)
  assert len(creados["mqtt"]) == 1, "respeta la espera de 30 s"
  real = time.monotonic
  monkeypatch.setattr(manager.time, "monotonic", lambda: real() + 31.)
  monkeypatch.setattr("time.monotonic", lambda: real() + 31.)
  assert _hasta(lambda: len(creados["mqtt"]) == 2)
  assert creados["mqtt"][0].parado and creados["mqtt"][1].vivo and len(creados["plano"]) == 1


def test_modo_banco_repone_carparams_al_entrar_en_carretera(bucle):
  _, estado = bucle
  p = Params()
  p.put("CarParams", b"viejo", True)
  p.put_bool("ForceOnroad", True, True)
  estado["started"] = True
  assert _hasta(lambda: not p.get_bool("IsOffroad"))
  assert p.get("CarParams") not in (None, b"viejo") and p.get("CarParamsSP") is not None


def test_sin_modo_banco_carparams_se_borra_como_siempre(bucle):
  _, estado = bucle
  p = Params()
  p.put("CarParams", b"viejo", True)
  estado["started"] = True
  assert _hasta(lambda: not p.get_bool("IsOffroad"))
  assert p.get("CarParams") is None


@pytest.mark.parametrize("antes,despues", [(2, 0), (1, 1), (3, 3)])
def test_test_max_no_sobrevive_al_reinicio(monkeypatch, antes, despues):
  monkeypatch.setattr(manager, "save_bootlog", lambda: None)
  monkeypatch.setattr(manager, "register", lambda show_spinner=False: "0123456789abcdef")
  p = Params()
  p.put("SteerTorqueMode", antes, True)
  manager.manager_init()
  assert p.get("SteerTorqueMode") == despues
