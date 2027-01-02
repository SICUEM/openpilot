"""
[ORBIT] Pantalla remota: interfaz 3X virtual (`grande`) dentro del proceso ui.

`SuperficieGrande` construye un `MainLayout` grande con su propia pila de navegacion, ticks,
raton, tamano (2160x1080) y `big_ui`, y lo dibuja a trozos sobre el frame fisico antes de que se
presente (ver `render`), dejandolo luego como estaba. Todo ese estado
se intercambia en `gui_app` solo mientras dura la construccion o el render (y se restaura
SIEMPRE). Diseno: docs/superpowers/specs/2026-12-01-orbit-pantalla-remota-design.md, seccion 5.

- Durante la construccion `messaging.PubMaster` es mudo: un segundo publicador de
  `bookmarkButton` en el mismo proceso le quitaria el canal al de la ui fisica.
- Las lecturas directas de raylib (`get_mouse_position`, `is_mouse_button_down`,
  `get_mouse_wheel_move`) y el scissor se envuelven UNA vez: devuelven el puntero virtual
  (y escalan el recorte) solo dentro del render virtual y en el hilo de render; el hilo del
  tactil fisico (MouseState, 140 Hz) llama a las mismas funciones y ve las originales.
- Los `ServerMonitor` que crea la superficie se pausan sin sesion.
- Vive para siempre: con el GC apagado destruirla dejaria ciclos.
"""
import math
import threading

import numpy as np
import raylib_nb as rl
import openpilot.cereal.messaging as messaging

from openpilot.orbit.pantalla_contrato import ALTO_GRANDE, ANCHO_GRANDE
from openpilot.selfdrive.ui.widgets import orbit_server
from openpilot.system.ui.lib.application import MouseEvent, MousePos, gui_app


class _Virtual:
  """Estado del puntero virtual y de si estamos dentro del render virtual (un solo objeto)."""
  activo = False
  hilo = 0
  escala = 1.0
  ox = 0        # esquina del trozo que se esta pintando (pixeles de la imagen de salida)
  oy = 0
  ancho_p = 0   # tamano de la pantalla fisica
  alto_p = 0
  x = 0.0
  y = 0.0
  abajo = False


_v = _Virtual()
_orig: dict = {}


def _en_virtual() -> bool:
  return _v.activo and threading.get_ident() == _v.hilo


def _get_mouse_position():
  if _en_virtual():
    return rl.Vector2(_v.x, _v.y)
  return _orig["get_mouse_position"]()


def _is_mouse_button_down(button):
  if _en_virtual():
    return _v.abajo and button == rl.MouseButton.MOUSE_BUTTON_LEFT
  return _orig["is_mouse_button_down"](button)


def _get_mouse_wheel_move():
  if _en_virtual():
    return 0.0
  return _orig["get_mouse_wheel_move"]()


def _begin_scissor_mode(x, y, width, height):
  # El recorte no pasa por la matriz: hay que llevarlo a pixeles del trozo a mano.
  if _en_virtual():
    e = _v.escala
    x0, y0 = int(x * e) - _v.ox, int(y * e) - _v.oy
    x1, y1 = x0 + int(math.ceil(width * e)), y0 + int(math.ceil(height * e))
    x0, y0, x1, y1 = max(0, x0), max(0, y0), min(_v.ancho_p, x1), min(_v.alto_p, y1)
    return _orig["scissor_crudo"](x0, y0, max(0, x1 - x0), max(0, y1 - y0))
  return _orig["begin_scissor_mode"](x, y, width, height)


def _instalar_envolturas() -> None:
  if _orig:
    return
  for nombre in ("get_mouse_position", "is_mouse_button_down", "get_mouse_wheel_move", "begin_scissor_mode"):
    _orig[nombre] = getattr(rl, nombre)
  # begin_scissor_mode puede venir ya escalado por gui_app (SCALE != 1): el crudo es el de raylib
  _orig["scissor_crudo"] = getattr(rl, "_orig_begin_scissor_mode", rl.begin_scissor_mode)
  vars(rl).update(get_mouse_position=_get_mouse_position, is_mouse_button_down=_is_mouse_button_down,
                  get_mouse_wheel_move=_get_mouse_wheel_move, begin_scissor_mode=_begin_scissor_mode)


class _PubMasterMudo:
  def __init__(self, *args, **kwargs):
    pass

  def send(self, *args, **kwargs):
    pass

  def wait_for_readers_to_update(self, *args, **kwargs):
    return True

  def all_readers_updated(self, *args, **kwargs):
    return True


def _verdadero() -> bool:
  return True


class SuperficieGrande:
  ANCHO = ANCHO_GRANDE
  ALTO = ALTO_GRANDE

  def __init__(self):
    self._pila: list = []
    self._ticks: list = []
    self.eventos: list[MouseEvent] = []
    self._ultimo_evento = MouseEvent(MousePos(0, 0), 0, False, False, False, 0.0)
    self._guardado: tuple = ()
    self._rect = rl.Rectangle(0, 0, self.ANCHO, self.ALTO)
    self.monitores: list = []
    _instalar_envolturas()
    _v.hilo = threading.get_ident()

    orig_init = orbit_server.ServerMonitor.__init__
    monitores = self.monitores

    def _init_registrado(mon, *args, **kwargs):
      orig_init(mon, *args, **kwargs)
      monitores.append(mon)

    orig_pm = messaging.PubMaster
    messaging.PubMaster = _PubMasterMudo
    orbit_server.ServerMonitor.__init__ = _init_registrado
    self._entrar(1.0)
    try:
      from openpilot.selfdrive.ui.layouts.main import MainLayout
      self.layout = MainLayout()
    finally:
      self._salir()
      orbit_server.ServerMonitor.__init__ = orig_init
      messaging.PubMaster = orig_pm

  @property
  def pila(self) -> list:
    return self._pila

  def _entrar(self, escala: float) -> None:
    g = gui_app
    self._guardado = (g._nav_stack, g._nav_stack_ticks, g._nav_stack_widgets_to_render, g._mouse_events,
                      g._last_mouse_event, g._width, g._height, g._scale)
    g._nav_stack = self._pila
    g._nav_stack_ticks = self._ticks
    g._nav_stack_widgets_to_render = 1
    g._mouse_events = self.eventos
    g._last_mouse_event = self._ultimo_evento
    g._width, g._height, g._scale = self.ANCHO, self.ALTO, escala
    g.big_ui = _verdadero
    _v.escala = escala

  def _salir(self) -> None:
    g = gui_app
    self._ultimo_evento = g._last_mouse_event
    (g._nav_stack, g._nav_stack_ticks, g._nav_stack_widgets_to_render, g._mouse_events,
     g._last_mouse_event, g._width, g._height, g._scale) = self._guardado
    self._guardado = ()
    g.__dict__.pop("big_ui", None)

  def inyectar(self, ev: MouseEvent) -> None:
    """Toque para el proximo render; tambien mueve el puntero de las lecturas directas."""
    self.eventos.append(ev)
    self._ultimo_evento = ev
    _v.x, _v.y, _v.abajo = ev.pos.x, ev.pos.y, ev.left_down

  def pausar_monitores(self) -> None:
    for m in self.monitores:
      m.pausar()

  def reanudar_monitores(self) -> None:
    for m in self.monitores:
      m.reanudar()

  def _pasada(self) -> None:
    for w in self._pila[-1:]:
      w.render(self._rect)

  def render(self, escala: float) -> np.ndarray:
    """Dibuja el widget de arriba de su pila y devuelve sus pixeles: (alto, ancho, RGBA), filas de
    abajo arriba, a `escala` sobre 2160x1080. Dentro de un frame ya dibujado y sin presentar.

    El motor de la 1.0 (CPU) solo es rapido sobre la pantalla, y solo la pantalla se puede leer:
    se pinta a trozos del tamano de la pantalla fisica y al acabar se deja esta como estaba.
    Los toques y los ticks se atienden una sola vez, en una pasada previa que no se captura, para
    que todos los trozos salgan del mismo estado."""
    ancho, alto = round(self.ANCHO * escala), round(self.ALTO * escala)
    salida = np.empty((alto, ancho, 4), np.uint8)
    rl.cpu.target_raylib()
    previa = rl.cpu.screen().copy()
    alto_p, ancho_p = previa.shape[:2]
    self._entrar(escala)
    _v.ancho_p, _v.alto_p = ancho_p, alto_p
    try:
      _v.activo = True
      for tick in self._ticks:
        tick()
      if self.eventos:
        self._trozo(0, 0, escala)
        self.eventos.clear()
      for y in range(0, alto, alto_p):
        b = min(alto_p, alto - y)
        for x in range(0, ancho, ancho_p):
          a = min(ancho_p, ancho - x)
          self._trozo(x, y, escala)
          rl.cpu.target_raylib()
          salida[alto - y - b:alto - y, x:x + a] = rl.cpu.screen()[alto_p - b:, :a]
    finally:
      _v.activo = False
      self.eventos.clear()
      self._salir()
      rl.cpu.target_raylib()
      rl.cpu.screen()[:] = previa
    return salida

  def _trozo(self, x: int, y: int, escala: float) -> None:
    _v.ox, _v.oy = x, y
    rl.clear_background(rl.BLACK)
    rl.rl_push_matrix()
    try:
      rl.rl_translatef(-x, -y, 0.0)
      rl.rl_scalef(escala, escala, 1.0)
      self._pasada()
    finally:
      rl.end_scissor_mode()   # si un widget lanzo a medias, no dejar el recorte activo
      rl.rl_pop_matrix()
