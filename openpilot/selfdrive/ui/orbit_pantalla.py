"""
[ORBIT] Pantalla remota, lado ui: captura fotogramas, los manda como JPEG por cereal
(`orbitPantalla`) e inyecta los toques que llegan del movil (`orbitPantallaCtl`).

Diseno y contrato: docs/superpowers/specs/2026-12-01-orbit-pantalla-remota-design.md (4.5, 4.6, 5).
Todo corre en el hilo de render: el control y los toques en el gancho post-frame (sin frame abierto) y la
captura en el gancho de captura (frame dibujado y sin presentar, el unico momento en que el motor grafico
de openpilot 1.0 deja leer los pixeles). La codificacion JPEG va en un hilo propio, dueno unico del
PubMaster, que se la encarga a un ffmpeg persistente: la 1.0 ya no trae Pillow.

El proceso ui corre con el GC apagado: nada de lo que se crea por frame o por captura forma
ciclos (tuplas, bytes, namedtuples y arrays; ningun closure ni bound method nuevo).
"""
import json
import os
import queue
import select
import subprocess
import threading
import time
import zlib

import numpy as np
import raylib_nb as rl

import openpilot.cereal.messaging as messaging
from openpilot.common.swaglog import cloudlog
from openpilot.orbit.pantalla_contrato import (ALTO_GRANDE, ANCHO_GRANDE, CALIDAD_DEFECTO, CALIDADES, GRANDE,
                                               SUPERFICIES, fps_max, superficie_auto)
from openpilot.selfdrive.ui import orbit_theme as t
from openpilot.selfdrive.ui.ui_state import device, ui_state
from openpilot.common.hardware import HARDWARE, PC
from openpilot.system.ui.lib.application import FontWeight, MouseEventRemoto, MousePos, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached

SIN_VIVO_S = 10.0          # sin `vivo` del manager: deja de capturar sola
LATIDO_S = 2.0             # sin cambios en pantalla: OrbitPantalla con jpeg vacio
COMPLETO_S = 6.0           # sin cambios en pantalla: fotograma completo igualmente (QoS 0 pierde)
MAX_JPEG = 1_000_000       # msgq aborta con mensajes > 1/3 de la cola (BIG = 10 MB): margen de sobra
BAJADA_CALIDAD = 25        # si el JPEG no cabe, se recodifica una vez con esta calidad menos
LOG_GRANDE_S = 10.0
DESPIERTO_S = 1.0          # cada cuanto se aplaza el apagado de pantalla
PLAZO_FFMPEG_S = 5.0
OCIOSO_S = 15.0            # el codificador sin trabajo suelta su ffmpeg
FILAS_CRC = 4             # se comprueba una fila de cada tantas: nada de la interfaz mide menos de 4 px
NO_DISPONIBLE = "superficie_no_disponible"

# En el comma la ui corre en SCHED_FIFO 53 en el nucleo 5, el mismo que plannerd y radard (FIFO 51).
# El trabajo de la pantalla remota se hace siempre en SCHED_OTHER para que ellos ganen en marcha.
ES_COMMA = not PC
NUCLEOS_CODIFICADOR = {0, 1, 2, 3}
_sched = os   # inyectable en tests


def bajar_prioridad():
  """Si el hilo esta en SCHED_FIFO lo pasa a SCHED_OTHER; devuelve lo anterior para restaurar_prioridad."""
  if not ES_COMMA:
    return None
  try:
    politica = _sched.sched_getscheduler(0)
    if politica != _sched.SCHED_FIFO:
      return None
    param = _sched.sched_getparam(0)
    _sched.sched_setscheduler(0, _sched.SCHED_OTHER, _sched.sched_param(0))
    return (politica, param)
  except OSError:
    cloudlog.exception("orbit pantalla: no se pudo bajar la prioridad")
    return None


def restaurar_prioridad(previa) -> None:
  if previa is None:
    return
  try:
    _sched.sched_setscheduler(0, previa[0], previa[1])
  except OSError:
    cloudlog.exception("orbit pantalla: no se pudo restaurar la prioridad")


def hilo_fuera_de_tiempo_real() -> None:
  """Para el hilo codificador: SCHED_OTHER para siempre (pid 0 = este hilo). El nucleo se lo pone la ui:
  en la 1.0 todos sus hilos siguen al de render (ver set_core_affinity en ui.py). Aqui solo se mueven
  bytes; comprimir lo hace ffmpeg en su proceso, fuera de ese nucleo."""
  if not ES_COMMA:
    return
  try:
    _sched.sched_setscheduler(0, _sched.SCHED_OTHER, _sched.sched_param(0))
  except OSError:
    cloudlog.exception("orbit pantalla: no se pudo sacar el codificador de tiempo real")


def _qscale(calidad: int) -> float:
  """Calidad JPEG de siempre (1-100) a la escala de ffmpeg (2 = mejor, 31 = peor): ambas multiplican la
  misma clase de tabla de cuantizacion, calidad 50 = tabla x1 = qscale 8."""
  factor = 50 / calidad if calidad < 50 else 2 - calidad / 50
  return min(31.0, max(2.0, 8 * factor))


class CodificadorJpeg:
  """Un ffmpeg persistente por combinacion de tamanos y calidad: entra RGBA de abajo arriba, sale JPEG."""

  def __init__(self):
    self._proc: subprocess.Popen | None = None
    self._clave: tuple = ()

  def codificar(self, datos, w_in: int, h_in: int, w: int, h: int, calidad: int) -> bytes:
    clave = (w_in, h_in, w, h, calidad)
    if clave != self._clave or self._proc is None or self._proc.poll() is not None:
      self.cerrar()
      self._abrir(clave)
    try:
      self._proc.stdin.write(datos)
      return self._leer(self._proc.stdout.fileno())
    except Exception:
      self.cerrar()   # a medias no se puede reutilizar
      raise

  def _abrir(self, clave: tuple) -> None:
    w_in, h_in, w, h, calidad = clave
    self._proc = subprocess.Popen(
      ["ffmpeg", "-v", "error", "-probesize", "32", "-analyzeduration", "0",
       "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{w_in}x{h_in}", "-i", "pipe:0",
       "-vf", f"vflip,scale={w}:{h}:flags=area", "-c:v", "mjpeg", "-threads", "1", "-pix_fmt", "yuvj420p",
       "-q:v", f"{_qscale(calidad):.1f}", "-fps_mode", "passthrough", "-flush_packets", "1", "-f", "rawvideo", "pipe:1"],
      stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
    self._clave = clave
    if ES_COMMA:
      try:
        _sched.sched_setaffinity(self._proc.pid, NUCLEOS_CODIFICADOR)
      except OSError:
        cloudlog.exception("orbit pantalla: no se pudo mover ffmpeg de nucleo")

  @staticmethod
  def _leer(fd: int) -> bytes:
    """Un JPEG entero. FFD9 (fin de imagen) no puede salir dentro de los datos: ahi FF va seguido de 00."""
    trozos: list[bytes] = []
    cola = b""
    while cola != b"\xff\xd9":
      if not select.select([fd], [], [], PLAZO_FFMPEG_S)[0]:
        raise TimeoutError("ffmpeg no responde")
      trozo = os.read(fd, 1 << 16)
      if not trozo:
        raise RuntimeError("ffmpeg ha terminado")
      trozos.append(trozo)
      cola = (cola + trozo[-2:])[-2:]
    return b"".join(trozos)

  def cerrar(self) -> None:
    p, self._proc, self._clave = self._proc, None, ()
    if p is None:
      return
    p.stdin.close()
    p.stdout.close()
    p.kill()
    p.wait()


TEXTO_GRANDE = "Pantalla en el móvil"
TEXTO_MICI = "en el móvil"


class PantallaRemota:
  def __init__(self):
    self._tipo = HARDWARE.get_device_type()
    self._sock = messaging.sub_sock('orbitPantallaCtl', conflate=False)
    # Se crea aqui (hilo de render, fuera de la construccion de la superficie, que sustituye
    # PubMaster por uno mudo); solo lo usa el hilo codificador.
    self._pm = messaging.PubMaster(['orbitPantalla'])
    self._cola: queue.Queue = queue.Queue(maxsize=1)

    self.sid: str | None = None
    self.sup = GRANDE
    self._q = CALIDAD_DEFECTO
    self._escala = 1.0       # escala de la imagen de salida sobre el tamano logico de la superficie
    self._jpeg_q = 65
    self._periodo = 1.0 / 8
    self._tam = (0, 0)       # tamano de la imagen de salida
    self._seq = 0
    self._crc: int | None = None
    self._ultimo_vivo = 0.0
    self._ultima_captura = 0.0
    self._ultimo_envio = 0.0
    self._ultimo_completo = 0.0
    self._ultimo_despierto = 0.0
    self._log_grande = -LOG_GRANDE_S

    self.superficie = None   # SuperficieGrande, perezosa y para siempre
    self.deshabilitadas: set[str] = set()

    # Medidas (ms acumulados, n) para diagnostico
    self.ms_captura = [0.0, 0]
    self.ms_codificacion = [0.0, 0]

    self._hilo = threading.Thread(target=self._bucle_codificador, name="orbit_pantalla_jpeg", daemon=True)
    self._hilo.start()

  # ------------------------------------------------------------------ gancho
  def gancho(self) -> None:
    """Gancho post-frame: control y toques. Nunca deja caer la ui."""
    ahora = time.monotonic()
    for msg in messaging.drain_sock(self._sock):
      try:
        self._procesar(json.loads(msg.orbitPantallaCtl.json), ahora)
      except Exception:
        cloudlog.exception("orbit pantalla: mensaje de control invalido")

    if self.sid is None:
      return
    if ahora - self._ultimo_vivo > SIN_VIVO_S:
      cloudlog.warning("orbit pantalla: sin vivo del manager, se para la sesion")
      self._parar()
      return

    if ahora - self._ultimo_despierto >= DESPIERTO_S:
      self._ultimo_despierto = ahora
      device._reset_interactive_timeout()
      if gui_app.sunnypilot_ui() and hasattr(ui_state, "reset_onroad_sleep_timer"):
        ui_state.reset_onroad_sleep_timer()

  def gancho_captura(self) -> None:
    """Gancho de captura: el frame esta dibujado y sin presentar. Nunca deja caer la ui."""
    if self.sid is None:
      return
    ahora = time.monotonic()
    if ahora - self._ultima_captura < self._periodo:
      return
    self._ultima_captura = ahora

    previa = bajar_prioridad()
    try:
      imagen = self._capturar()
      crc = zlib.crc32(imagen[::FILAS_CRC].tobytes())
      completo = crc != self._crc or ahora - self._ultimo_completo >= COMPLETO_S
      # la pantalla se reescribe en el siguiente frame: se copia, pero solo si se va a mandar
      datos = imagen.tobytes() if completo and not self._cola.full() else None
    except Exception:
      self._fallo()
      return
    finally:
      restaurar_prioridad(previa)
    self.ms_captura[0] += (time.monotonic() - ahora) * 1000
    self.ms_captura[1] += 1

    solo_ver = ui_state.started
    w, h = self._tam
    if completo:
      # Tambien sin cambios cada COMPLETO_S: si los ultimos fotogramas se perdieron (QoS 0)
      # la app no se queda con una imagen desfasada.
      if datos is None:
        return   # el codificador va ocupado: se descarta y se reintenta en la proxima captura
      alto, ancho = imagen.shape[:2]
      item = (self.sid, self._seq + 1, w, h, self.sup, (datos, ancho, alto), self._jpeg_q, int(ahora * 1000), "", solo_ver)
      try:
        self._cola.put_nowait(item)
      except queue.Full:
        return
      self._seq += 1
      self._crc = crc
      self._ultimo_envio = self._ultimo_completo = ahora
    elif ahora - self._ultimo_envio >= LATIDO_S:
      try:
        self._cola.put_nowait((self.sid, self._seq, w, h, self.sup, None, 0, int(ahora * 1000), "", solo_ver))
        self._ultimo_envio = ahora
      except queue.Full:
        pass

  # ------------------------------------------------------------------ control
  def _procesar(self, d: dict, ahora: float) -> None:
    k = d.get("k")
    sid = d.get("sid")
    if k == "inicio":
      self._iniciar(str(sid), d.get("sup"), d.get("q"), ahora)
    elif sid != self.sid or self.sid is None:
      return
    elif k == "vivo":
      self._ultimo_vivo = ahora
    elif k == "ev":
      self._toques(d.get("ev") or [])
    elif k == "fin":
      self._parar()

  def _iniciar(self, sid: str, sup, q, ahora: float) -> None:
    sup = sup if sup in SUPERFICIES else superficie_auto(self._tipo)
    q = q if q in CALIDADES else CALIDAD_DEFECTO
    if sup in self.deshabilitadas:
      self._estado(sid, sup, NO_DISPONIBLE)
      self._parar()
      return

    if sid != self.sid:
      self._seq = 0
    if self.sid is not None and sup != self.sup:
      self._soltar_superficie()
    self.sid, self.sup, self._q = sid, sup, q
    self._crc = None
    self._ultimo_vivo = ahora
    self._ultimo_despierto = 0.0
    self._ultimo_envio = self._ultimo_completo = ahora
    escala, self._jpeg_q, _ = CALIDADES[q]
    self._periodo = 1.0 / fps_max(q, sup, self._tipo)

    try:
      if sup == GRANDE:
        if self.superficie is None:
          from openpilot.selfdrive.ui.orbit_superficie import SuperficieGrande
          previa = bajar_prioridad()   # construir la UI grande cuesta: nunca en tiempo real
          try:
            self.superficie = SuperficieGrande()
          finally:
            restaurar_prioridad(previa)
        self.superficie.reanudar_monitores()
        self._escala = escala
        self._tam = (round(ANCHO_GRANDE * escala), round(ALTO_GRANDE * escala))
      else:
        # la escala de la tabla es sobre 2160 de ancho; en una pantalla mas pequena, como mucho 1:1
        self._escala = min(1.0, escala * ANCHO_GRANDE / gui_app.width)
        self._tam = (round(gui_app.width * self._escala), round(gui_app.height * self._escala))
    except Exception:
      self._fallo()

  def _parar(self) -> None:
    if self.sid is not None:
      self._soltar_superficie()
    self.sid = None

  def _soltar_superficie(self) -> None:
    if self.sup == GRANDE and self.superficie is not None:
      self.superficie.eventos.clear()
      self.superficie.pausar_monitores()

  def _fallo(self) -> None:
    cloudlog.exception(f"orbit pantalla: superficie {self.sup} no disponible")
    self.deshabilitadas.add(self.sup)
    if self.sid is not None:
      self._estado(self.sid, self.sup, NO_DISPONIBLE)
    self._parar()

  def _estado(self, sid: str, sup: str, estado: str) -> None:
    # Hilo de render (SCHED_FIFO en el comma): nunca esperar. Si se pierde el aviso, el
    # manager caduca la sesion por su cuenta.
    try:
      self._cola.put_nowait((sid, self._seq, 0, 0, sup, None, 0, int(time.monotonic() * 1000), estado, ui_state.started))
    except queue.Full:
      cloudlog.error(f"orbit pantalla: no se pudo publicar el estado {estado}")

  # ------------------------------------------------------------------ toques
  def _toques(self, lote: list) -> None:
    # En marcha la pantalla remota es SOLO VER: ningun toque del movil llega a la interfaz
    # (diseno 6). Los fotogramas salen marcados soloVer.
    if not lote or ui_state.started:
      return
    if self.sup == GRANDE:
      ancho, alto = ANCHO_GRANDE, ALTO_GRANDE
    else:
      ancho, alto = gui_app.width, gui_app.height
    ahora = time.monotonic()
    t_ultimo = float(lote[-1][3])
    eventos = []
    for fase, x, y, t_rel in lote:
      ts = ahora - (t_ultimo - float(t_rel)) / 1000.0
      pos = MousePos(float(x) * ancho, float(y) * alto)
      # MouseEventRemoto: los widgets solo-fisico (lo que concede autoridad) no lo ven.
      if fase == "d":
        eventos.append(MouseEventRemoto(pos, 0, True, False, True, ts))
      elif fase == "m":
        eventos.append(MouseEventRemoto(pos, 0, False, False, True, ts))
      elif fase == "u":
        eventos.append(MouseEventRemoto(pos, 0, False, True, False, ts))

    if self.sup == GRANDE:
      if self.superficie is not None:
        for ev in eventos:
          self.superficie.inyectar(ev)
    else:
      raton = gui_app._mouse
      with raton._lock:
        raton._events.extend(eventos)

  # ------------------------------------------------------------------ captura
  def _capturar(self) -> np.ndarray:
    """Pixeles RGBA, filas de abajo arriba. En el espejo es la propia pantalla: no guardar sin copiar."""
    if self.sup == GRANDE:
      return self.superficie.render(self._escala)
    rl.cpu.target_raylib()
    return rl.cpu.screen()

  # ------------------------------------------------------------------ codificador
  def _bucle_codificador(self) -> None:
    hilo_fuera_de_tiempo_real()
    codificador = CodificadorJpeg()
    while True:
      try:
        sid, seq, w, h, sup, datos, calidad, t_ms, estado, solo_ver = self._cola.get(timeout=OCIOSO_S)
      except queue.Empty:
        codificador.cerrar()   # sin sesion: no dejar un ffmpeg vivo para nada
        continue
      try:
        jpeg = b""
        if datos is not None:
          t0 = time.monotonic()
          jpeg = self._codificar(codificador, *datos, w, h, calidad)
          self.ms_codificacion[0] += (time.monotonic() - t0) * 1000
          self.ms_codificacion[1] += 1
          if jpeg is None:
            continue
        msg = messaging.new_message('orbitPantalla')
        op = msg.orbitPantalla
        op.sid = sid
        op.seq = seq
        op.ancho = w
        op.alto = h
        op.superficie = sup
        op.jpeg = jpeg
        op.tCapturaMs = t_ms
        op.estado = estado
        op.soloVer = solo_ver
        self._pm.send('orbitPantalla', msg)
      except Exception:
        cloudlog.exception("orbit pantalla: fallo al codificar o publicar")

  def _codificar(self, codificador: CodificadorJpeg, datos: bytes, w_in: int, h_in: int, w: int, h: int, calidad: int) -> bytes | None:
    """JPEG del fotograma; None si ni recodificado cabe en MAX_JPEG (se descarta)."""
    for q in (calidad, max(5, calidad - BAJADA_CALIDAD)):
      jpeg = codificador.codificar(datos, w_in, h_in, w, h, q)
      if len(jpeg) <= MAX_JPEG:
        return jpeg
    ahora = time.monotonic()
    if ahora - self._log_grande >= LOG_GRANDE_S:
      self._log_grande = ahora
      cloudlog.warning(f"orbit pantalla: fotograma descartado, JPEG de {len(jpeg)} B con calidad {q}")
    return None

  # ------------------------------------------------------------------ indicador
  def dibujar_indicador(self) -> None:
    """Pildora en la pantalla fisica mientras hay sesion (dentro del frame, coordenadas logicas)."""
    if self.sid is None:
      return
    grande = gui_app.big_ui()
    texto, tam, alto, pad, r_punto, y = ((TEXTO_GRANDE, 34, 64, 30, 9, 18) if grande else (TEXTO_MICI, 18, 30, 12, 5, 6))
    fuente = gui_app.font(FontWeight.SEMI_BOLD)
    m = measure_text_cached(fuente, texto, tam)
    ancho = pad * 2 + r_punto * 2 + pad // 2 + m.x
    x = (gui_app.width - ancho) / 2
    rl.draw_rectangle_rounded(rl.Rectangle(x, y, ancho, alto), 1.0, 16, t.con_alfa(t.SUP3, 0.92))
    rl.draw_rectangle_rounded_lines_ex(rl.Rectangle(x, y, ancho, alto), 1.0, 16, 2, t.BORDE)
    rl.draw_circle(int(x + pad + r_punto), int(y + alto / 2), r_punto, t.PULSO)
    rl.draw_text_ex(fuente, texto, rl.Vector2(x + pad + r_punto * 2 + pad // 2, y + (alto - m.y) / 2), tam, 0, t.TEXTO1)
