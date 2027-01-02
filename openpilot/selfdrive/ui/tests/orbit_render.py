"""Lectura de la pantalla para las pruebas y capturas de ORBIT.

El motor grafico de openpilot 1.0 (raylib_nb, por CPU) solo deja leer la pantalla, y solo con el
frame dibujado y sin presentar: hay que llamar a `leer` entre begin_drawing y end_drawing.
"""
import numpy as np
import raylib_nb as rl


def leer() -> np.ndarray:
  """Copia del frame actual: (alto, ancho, RGB), de arriba abajo."""
  rl.cpu.target_raylib()
  return rl.cpu.screen()[::-1, :, :3].copy()


def guardar(ruta: str, px: np.ndarray) -> None:
  from PIL import Image
  Image.fromarray(px).save(ruta)
