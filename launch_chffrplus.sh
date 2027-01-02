#!/usr/bin/env bash

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null && pwd )"

source "$DIR/launch_env.sh"

function agnos_init {
  # TODO: move this to agnos
  sudo rm -f /data/etc/NetworkManager/system-connections/*.nmmeta
  rm -f /data/scons_cache/config.lock

  # set success flag for current boot slot
  sudo abctl --set_success
}

function agnos_update {
  # Check if AGNOS update is required
  if [ "$(< /VERSION)" != "$AGNOS_VERSION" ]; then
    AGNOS_PY="$DIR/openpilot/common/hardware/comma/agnos.py"
    MANIFEST="$DIR/openpilot/system/hardware/comma/agnos.json"
    # [ORBIT] El comma 3 (tici) lleva SU PROPIO manifiesto, agnos_tici.json. NO usar aqui el
    # del 3X/4: incluye cargadores de arranque (xbl, abl...) que no son para el comma 3 y lo
    # dejan inservible. Hasta la migracion a openpilot 1.0 ORBIT instalaba en el comma 3 el
    # mismo AGNOS 18.4 que en el 3X (marcado EXPERIMENTAL); se cambio en enero de 2027 al
    # recuperar sunnypilot el soporte del comma 3 con imagen propia. agnos.py ademas lo
    # bloquea (load_manifest). Ver orbit/docs/MIGRACION_OPENPILOT_1_0.md.
    if grep -q "comma tici" /sys/firmware/devicetree/base/model; then
      TICI=1
      MANIFEST="$DIR/openpilot/common/hardware/comma/agnos_tici.json"
    fi
    # [ORBIT] Fase narrada en pantalla y con cortafuegos anti-bucle (orbit/agnos_update.py).
    # Si el script no esta, se hace exactamente lo que hace upstream.
    if [ -f "$DIR/orbit/agnos_update.py" ]; then
      python3 "$DIR/orbit/agnos_update.py" "$AGNOS_PY" "$MANIFEST" "$AGNOS_VERSION" || true
    else
      if "$AGNOS_PY" --verify "$MANIFEST"; then
        sudo reboot
      fi
      while true; do
        "$DIR/openpilot/common/hardware/comma/updater" "$AGNOS_PY" "$MANIFEST"
        # the updater doesn't run on the comma three's AGNOS 12
        [ -n "$TICI" ] && "$AGNOS_PY" --swap "$MANIFEST" && sudo reboot
      done
    fi
  else
    rm -f /data/orbit_agnos_attempts.json
  fi
}

# [ORBIT] Registro persistente del arranque (/data/orbit_boot.log): una linea por
# fase. Si el arranque muere, failsafe_screen.py lo ensena en pantalla.
function orbit_log {
  if [ -f "$DIR/orbit/boot_log.py" ]; then
    python3 "$DIR/orbit/boot_log.py" "$@" || true
  else
    echo "[ORBIT boot] $*"
  fi
}

function launch {
  # Remove orphaned git lock if it exists on boot
  [ -f "$DIR/.git/index.lock" ] && rm -f "$DIR/.git/index.lock"

  # Check to see if there's a valid overlay-based update available. Conditions
  # are as follows:
  #
  # 1. The DIR init file has to exist, with a newer modtime than anything in
  #    the DIR Git repo. This checks for local development work or the user
  #    switching branches/forks, which should not be overwritten.
  # 2. The FINALIZED consistent file has to exist, indicating there's an update
  #    that completed successfully and synced to disk.

  if [ -f "${DIR}/.overlay_init" ]; then
    find "${DIR}/.git" -newer "${DIR}/.overlay_init" | grep -q '.' 2> /dev/null
    if [ $? -eq 0 ]; then
      echo "${DIR} has been modified, skipping overlay update installation"
    else
      if [ -f "${STAGING_ROOT}/finalized/.overlay_consistent" ]; then
        if [ ! -d /data/safe_staging/old_openpilot ]; then
          echo "Valid overlay update found, installing"
          LAUNCHER_LOCATION="${BASH_SOURCE[0]}"

          mv "$DIR" /data/safe_staging/old_openpilot
          mv "${STAGING_ROOT}/finalized" "$DIR"
          cd "$DIR"
          # releases before the openpilot/ move can't swap AGNOS on newer AGNOS, use ours
          [ ! -L system/hardware/tici/agnos.json ] && /data/safe_staging/old_openpilot/openpilot/common/hardware/comma/agnos.py --verify system/hardware/tici/agnos.json && sudo reboot

          echo "Restarting launch script ${LAUNCHER_LOCATION}"
          unset AGNOS_VERSION
          exec "${LAUNCHER_LOCATION}"
        else
          echo "openpilot backup found, not updating"
          # TODO: restore backup? This means the updater didn't start after swapping
        fi
      fi
    fi
  fi

  # handle pythonpath
  ln -sfn "$(pwd)" /data/pythonpath
  export PYTHONPATH="$PWD"

  # submodule package symlinks for PYTHONPATH imports on device.
  # on PC these come from editable installs via pyproject.toml / uv.
  ln -sfn msgq_repo/msgq msgq
  ln -sfn opendbc_repo/opendbc opendbc
  ln -sfn rednose_repo/rednose rednose
  ln -sfn teleoprtc_repo/teleoprtc teleoprtc
  ln -sfn tinygrad_repo/tinygrad tinygrad

  # [ORBIT] Baliza de arranque: durante 30 min emite por UDP/WiFi el estado del
  # dispositivo (fase, procesos, tmux, AGNOS) para verlo desde un PC cuando la
  # pantalla se queda en el logo. Segundo plano, nunca bloquea (orbit/boot_beacon.py).
  if [ -f "$DIR/orbit/boot_beacon.py" ]; then
    (python3 "$DIR/orbit/boot_beacon.py" >/dev/null 2>&1 &) || true
  fi

  # modelo real: el mismo script arranca comma 3, 3X y 4
  ORBIT_MODELO="$(tr -d '\0' < /sys/firmware/devicetree/base/model 2>/dev/null)"
  orbit_log "arranque ${ORBIT_MODELO:-dispositivo desconocido}: commit $(git -C "$DIR" rev-parse --short HEAD 2>/dev/null) | AGNOS del dispositivo: $(cat /VERSION 2>/dev/null) | exigido: $AGNOS_VERSION"

  # hardware specific init
  if [ -f /AGNOS ]; then
    agnos_init
    orbit_log "agnos_init OK"
  fi

  # [ORBIT] Auto-reparacion de la instalacion (orbit/install_repair.py).
  #
  # Si el arbol tiene punteros git-lfs sin descargar o submodulos vacios, lo
  # arregla aqui, informando por el spinner y con todo lo de red acotado por
  # timeout. En un arbol sano no ejecuta nada. Va DESPUES de agnos_init (que
  # marca la particion como buena con `abctl --set_success`) y ANTES de
  # agnos_update, porque el binario `updater` que esa comprobacion ejecuta es
  # el mismo un fichero LFS. Nunca puede fallar hacia arriba; el `timeout`
  # externo es la ultima red de seguridad si el script se quedase colgado.
  if [ -f "$DIR/orbit/install_repair.py" ]; then
    timeout -k 15 1800 python3 "$DIR/orbit/install_repair.py" || true
  fi

  if [ -f /AGNOS ]; then
    agnos_update
    orbit_log "agnos_update terminado sin reiniciar"
  fi

  # write tmux scrollback to a file
  tmux capture-pane -pq -S-1000 > /tmp/launch_log

  # start manager
  cd openpilot/system/manager
  if [ ! -f "$DIR/prebuilt" ]; then
    orbit_log "build.py: inicio"
    ./build.py
    orbit_log "build.py: terminado rc=$?"
  fi
  orbit_log "manager.py: inicio"
  ./manager.py
  orbit_log "manager.py: terminado rc=$?"

  # if broken, keep on screen error
  # [ORBIT] ...y ensenar el registro del arranque en pantalla (solo pyray).
  if [ -f "$DIR/orbit/failsafe_screen.py" ]; then
    python3 "$DIR/orbit/failsafe_screen.py" /data/orbit_boot.log /tmp/launch_log || true
  fi
  while true; do sleep 1; done
}

launch
