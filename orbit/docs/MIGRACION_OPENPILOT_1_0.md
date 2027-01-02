# Migración a openpilot 1.0 (sunnypilot `master10`)

Merge de `master10` (`949eb228c`) sobre `orbit-master` (`d7ead44c5`), enero de 2027. Aquí queda lo
que **no** se puede deducir leyendo el código.

## AGNOS en el comma 3: NO usar el manifiesto del 3X

| Dispositivo | Manifiesto |
|---|---|
| comma 3 (tici) | `openpilot/common/hardware/comma/agnos_tici.json` |
| comma 3X, comma 4 | `openpilot/common/hardware/comma/agnos.json` |

Antes, ORBIT instalaba en el comma 3 el mismo AGNOS 18.4 que en el 3X (marcado como EXPERIMENTAL).
Ese manifiesto incluye los cargadores de arranque (`xbl`, `abl`...) del 3X/4, que **dejan inservible
un comma 3**. sunnypilot recuperó su soporte con una imagen propia y `agnos.py` rechaza cualquier
otra (`load_manifest`). No quitar esa comprobación ni unificar los manifiestos.

`launch_chffrplus.sh` es ahora único para los tres dispositivos (antes el comma 3 tenía el suyo en
`sunnypilot/system/hardware/c3/`). Las fases de ORBIT (registro, baliza, autorreparación, AGNOS
narrado con límite de intentos, pantalla de fallo) se conservan.

## Mensajes cereal de ORBIT renumerados

sunnypilot ocupó números que usaba ORBIT. Los nuestros van ahora al final de los huecos reservados:

| Mensaje | Antes | Ahora |
|---|---|---|
| `orbitCommandState` | 136 | 145 |
| `orbitPantalla` | 137 | 144 |
| `orbitPantallaCtl` | 138 | 143 |
| `driverThumbnail` | 152 | 142 |
| `jetsonThumbnail` | 153 | 141 |
| eventos `laneChangeBlockedLeft/Right` | 24 / 25 | 26 / 27 |

Los logs grabados antes de la migración hay que leerlos con el esquema antiguo. La Jetson no se ve
afectada: habla por ZMQ (JPEG y torque/JSON), no cereal.

## Nombres de la app y el backend

openpilot 1.0 renombró servicios y campos. Lo que ORBIT publica por MQTT **no cambia**; la traducción
está en `orbit/compat_cereal.py`.

## msgq: pendiente de publicar

ORBIT usa `NUM_READERS 31` y sunnypilot trae 25. Hay que publicar ese cambio en nuestro fork
(`Dragoadri/msgq`, rama nueva sobre `5ae2281`) y apuntar ahí el submódulo y `.gitmodules`. Hasta entonces,
quien clone la rama recibe 25. Medido en el simulador sin pantalla, grabación ni internet: 14 lectores de
`carState`. Ver `tools/orbit/README_commissue_msgq.md`.

## Datos que cambian de valor en 1.0

- `experimental` (telemetría): siempre `False`. El modo experimental ya no existe.
- `vehicle.bsm` (capacidades): siempre `False`. openpilot 1.0 ya no rellena `carParams.enableBsm`. Pendiente.
- Eventos nuevos de 1.0 (`bigModelFailed`, `carNotReady`, `sleepWarning`...): salen con `cod=0` hasta
  acordar códigos con el backend.

## Tutorial de sunnypilot

Para arrancar en carretera, `hardwared` exige ahora también `CompletedTrainingVersionSP`. Tras
actualizar, cada dispositivo pedirá completar ese tutorial una vez.

## Pruebas

openpilot 1.0 usa unittest y quitó `pytest` y el `conftest.py` raíz. Las pruebas de ORBIT siguen en
pytest: el `conftest.py` actual solo aísla `Params` y msgq por prueba. Sin él se contaminan entre sí.

## Control del coche

- **Cambio de carril remoto:** 1.0 ya no pasa por `laneChangeFinishing`; sin intermitente, una
  maniobra completada acaba en `off`, igual que una cortada. `desire_helper` lo distingue con
  `_orbit_lc_completada`. Sin eso, la app vería como fallidas maniobras que sí se hicieron.
- **Borde de la calzada:** si el conductor activa `RoadEdgeLaneChangeEnabled` (nuevo en 1.0), una orden
  remota hacia el borde se rechaza con `GATE_ROAD_EDGE` (motivo nuevo para la app).
- **Dirección por curvatura** (VW MEB, nuevo en 1.0): los modos de volante 1 y 2 y el esquive por `torque`
  no tienen efecto en esos coches, porque no se dirigen por par. El esquive por `curvature` sí.
- `OrbitCommandLink` se traga un import roto y deja el coche sin mando remoto sin avisar. Lo vigila
  `test_controlsd_modos.py`.

## Servicios

- **Claves que solo escribe la pantalla del comma:** la lista está ahora en
  `openpilot/sunnypilot/sunnylink/athena/params_guard.py` y vale para sunnylink y para el canal
  Bluetooth nuevo de 1.0. Toda clave de ORBIT que dé autoridad tiene que ir ahí.
- **Módulos precargados en `manager.py`:** 1.0 ya no preimporta los procesos. Lo que importen tarde los
  hilos de ORBIT y también use un proceso de control hay que precargarlo, o el hijo puede colgarse.
- **Registro:** ORBIT no guarda `UnregisteredDevice` en disco, así que un fallo de red se reintenta.

## Pantalla

- **Motor gráfico:** 1.0 cambia `pyray` por `raylib_nb`, que dibuja con la CPU. Es estricto con los tipos
  (`rl.Vector2`, no tuplas) y no tiene `draw_triangle`, `draw_text` ni `export_image`.
- **Pantalla remota:** leer una textura devuelve siempre ceros. Solo se puede leer `rl.cpu.screen()`, y solo
  entre `begin_drawing` y `end_drawing`. Por eso la captura se hace dentro del frame
  (`gui_app.set_gancho_captura`), la interfaz grande virtual se pinta por trozos sobre la pantalla física
  (`orbit_superficie.py`) y el JPEG lo hace un `ffmpeg` persistente (`CodificadorJpeg`).
  **Sin medir en un comma 4:** en PC, 10-15 ms por captura y 5-15 ms por JPEG.
- **Dependencias:** 1.0 quita `pillow` y `qrcode` del dispositivo. El QR sale de `openpilot.common.qrcode`;
  `pillow` queda solo en el extra `testing`.
- **Inicio:** no se usa `HomeLayoutSP`, que tapaba la cabecera de ORBIT, ni su rótulo "sunnypilot" en el comma 4.
- **Ajustes:** desaparece la casilla del modo experimental. En su hueco va la velocidad inicial de crucero de
  1.0, solo en coches con control longitudinal y sin crucero propio.
- **Actualizador de AGNOS:** el de 1.0 es un ejecutable que exige glibc 2.38. `orbit/agnos_update.py` lo
  comprueba y, si no puede correr, flashea sin interfaz, como antes cuando faltaba `pyray`.
- **Toques sintéticos:** `MouseEvent.t` va en `time.monotonic()`. Con otro reloj, la pulsación larga de 1.0
  se dispara al instante y el toque no hace nada.
- **Textos:** los tutoriales de sunnypilot siguen diciendo "sunnypilot", como antes.

## Simulador

- Se ejecuta desde `openpilot/tools/sim/`. Conserva mapas, tráfico, obstáculos, miniatura y envío a la Jetson.
- **MetaDrive:** 1.0 lo quitó de las dependencias; ORBIT lo mantiene en el extra `tools`.
- **Marca de tiempo de las cámaras:** carretera y gran angular comparten la misma (`_tick_eof`), porque modeld
  las empareja por tiempo. El merge automático había dejado un segundo envío de cada imagen; se quitó.
- sunnypilot tiene desactivado en 1.0 el test que conduce de principio a fin (`test_driving`).
- **Modelo en la GPU del PC:** se perdió la opción `TG_BACKEND` de ORBIT. El `SConscript` de modeld de 1.0 es otro
  y en PC siempre compila para CPU.

## Comprobado en PC (enero de 2027)

- Compilación completa y 187 de 190 ficheros de test. Los otros tres: `test_telemetria_v2` (códigos de eventos,
  pendiente), `test_default_model` (lee de `HEAD`; necesita el commit del merge) y `test_processes` (no es de pytest).
- Simulador: openpilot con ORBIT se activa y conduce sin bloqueos, con un **modelo simulado** que pide ir recto.
  El modelo real arranca, pero en CPU va a 1 Hz y no permite conducir.

## Pendiente

- Publicar `msgq` (arriba).
- Probar en comma 3, 3X y 4: instalación, AGNOS, pantalla remota, telemetría, órdenes y Jetson.
- App y backend: códigos de los eventos nuevos, motivo `GATE_ROAD_EDGE` y otra fuente para `vehicle.bsm`.
- Conducir en el simulador con el modelo real en una GPU.
