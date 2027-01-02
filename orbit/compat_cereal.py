#!/usr/bin/env python3
"""Nombres de ORBIT <-> nombres de cereal de este build.

openpilot 1.0 renombro servicios y campos. Los nombres que ORBIT publica por MQTT (topics,
parametros `<canal>_toggle`, claves del JSON) son un CONTRATO con la app y el backend, asi que
NO siguen esos renombres: dentro de ORBIT se usa siempre el nombre de siempre y la traduccion
se hace solo aqui, en el borde con cereal. En el proximo rebase se toca este fichero y nada mas.
"""

# nombre ORBIT (el del contrato MQTT) -> servicio cereal
SERVICIO_CEREAL = {
  "liveCalibration": "extrinsicsCalibration",   # openpilot 1.0
}


# (fuente ORBIT, ruta del descriptor) -> ruta cereal. El `origen` de cada Campo forma parte de la
# firma del descriptor que comparan backend y app, por eso se queda como estaba.
RUTA_CEREAL = {
  ("radarState", "leadOne.status"): "leadOne.present",
  # 1.0 (Autospeed) retiro el modo experimental: nadie escribe ya este campo y sale False.
  ("selfdriveState", "experimentalMode"): "deprecated.experimentalMode",
}


def ruta_cereal(fuente: str, ruta: str) -> str:
  return RUTA_CEREAL.get((fuente, ruta), ruta)


def servicio_cereal(nombre: str) -> str:
  return SERVICIO_CEREAL.get(nombre, nombre)


def payload_v1(canal: str, datos: dict) -> dict:
  """Repone en el payload v1 (to_dict() crudo de cereal) las claves que 1.0 renombro.

  Se anaden sin quitar las nuevas. radarState.lead*.status paso a llamarse `present`; sin esto
  la app lee `status` ausente y deja de ver el coche de delante.
  """
  if canal == "radarState":
    for lead in ("leadOne", "leadTwo"):
      d = datos.get(lead)
      if isinstance(d, dict) and "present" in d:
        d.setdefault("status", d["present"])
  return datos
