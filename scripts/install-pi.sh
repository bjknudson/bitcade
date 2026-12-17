#!/usr/bin/env bash
set -euo pipefail

APP_ROOT="${BITCADE_APP_ROOT:-/opt/bitcade/app}"
VENV_DIR="${BITCADE_VENV_DIR:-/opt/bitcade/venv}"
DATA_DIR="${BITCADE_DATA_DIR:-/var/lib/bitcade}"
ENV_DIR="${BITCADE_ENV_DIR:-/etc/bitcade}"
ENV_FILE="${BITCADE_ENV_FILE:-${ENV_DIR}/bitcade.env}"
SERVICE_FILE="/etc/systemd/system/bitcade.service"
KIOSK_SERVICE_FILE="/etc/systemd/system/bitcade-kiosk.service"
INSTALL_USER="${BITCADE_USER:-${SUDO_USER:-$USER}}"
INSTALL_KIOSK="${BITCADE_INSTALL_KIOSK:-0}"
START_KIOSK_NOW="${BITCADE_START_KIOSK:-0}"
KIOSK_WINDOW_SIZE="${BITCADE_KIOSK_WINDOW_SIZE:-}"
KIOSK_XRANDR_MODE="${BITCADE_KIOSK_XRANDR_MODE:-preferred}"
SET_HOSTNAME="${BITCADE_HOSTNAME:-}"
WIFI_POWER_SAVE="${BITCADE_WIFI_POWER_SAVE:-keep}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SUDO=""

if [[ "${EUID}" -ne 0 ]]; then
  SUDO="sudo"
fi

usage() {
  cat <<USAGE
Usage: scripts/install-pi.sh [--with-kiosk] [--hostname NAME] [--disable-wifi-power-save]

Options:
  --with-kiosk            Also install a tty1 kiosk service for Raspberry Pi OS Lite/headless installs with a connected monitor and keyboard.
  --hostname NAME         Rename this machine so student devices can reach it at http://NAME.local:8080/student.
  --disable-wifi-power-save
                          Turn off Wi-Fi power saving, for a cabinet that serves student uploads over Wi-Fi.
                          Power saving can make it slow or unreachable from student devices. Not needed on Ethernet.

Environment overrides:
  BITCADE_APP_ROOT, BITCADE_VENV_DIR, BITCADE_DATA_DIR, BITCADE_ENV_DIR,
  BITCADE_ENV_FILE, BITCADE_USER, BITCADE_INSTALL_KIOSK, BITCADE_START_KIOSK,
  BITCADE_KIOSK_WINDOW_SIZE, BITCADE_KIOSK_XRANDR_MODE, BITCADE_HOSTNAME,
  BITCADE_WIFI_POWER_SAVE (keep or off; default keep)
USAGE
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --with-kiosk)
      INSTALL_KIOSK="1"
      shift
      ;;
    --hostname)
      if [[ $# -lt 2 ]]; then
        echo "--hostname needs a name, such as --hostname bitcade" >&2
        exit 2
      fi
      SET_HOSTNAME="$2"
      shift 2
      ;;
    --hostname=*)
      SET_HOSTNAME="${1#*=}"
      shift
      ;;
    --disable-wifi-power-save)
      WIFI_POWER_SAVE="off"
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if [[ -n "${SET_HOSTNAME}" && ! "${SET_HOSTNAME}" =~ ^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$ ]]; then
  echo "Hostname '${SET_HOSTNAME}' is not valid. Use lowercase letters, numbers, and dashes, such as bitcade." >&2
  exit 2
fi

if [[ "${WIFI_POWER_SAVE}" != "off" && "${WIFI_POWER_SAVE}" != "keep" ]]; then
  echo "BITCADE_WIFI_POWER_SAVE must be keep or off." >&2
  exit 2
fi

run_as_root() {
  ${SUDO} "$@"
}

run_as_user() {
  if [[ "${EUID}" -eq 0 ]]; then
    sudo -u "${INSTALL_USER}" "$@"
  else
    "$@"
  fi
}

apt_package_has_candidate() {
  local package="$1"
  local candidate
  candidate="$(apt-cache policy "${package}" 2>/dev/null | awk '/Candidate:/ {print $2; exit}')"
  [[ -n "${candidate}" && "${candidate}" != "(none)" ]]
}

find_chromium_bin() {
  local candidate
  for candidate in chromium-browser chromium x-www-browser; do
    if command -v "${candidate}" >/dev/null 2>&1; then
      printf '%s\n' "${candidate}"
      return 0
    fi
  done
  return 1
}

preflight_kiosk() {
  bash -n "${REPO_ROOT}/scripts/launch-kiosk.sh"

  if ! command -v startx >/dev/null 2>&1; then
    echo "Kiosk preflight failed: startx was not found. Install xinit before enabling kiosk mode." >&2
    exit 1
  fi

  if ! find_chromium_bin >/dev/null; then
    echo "Kiosk preflight failed: Chromium was not found. Install chromium or chromium-browser before enabling kiosk mode." >&2
    exit 1
  fi
}

# Student devices find the cabinet at NAME.local through mDNS. Raspberry Pi OS ships
# avahi-daemon, but a trimmed or older image may have it disabled.
enable_mdns() {
  if [[ -n "$(systemctl list-unit-files --no-legend avahi-daemon.service 2>/dev/null)" ]]; then
    run_as_root systemctl enable --now avahi-daemon.service || echo "Warning: could not start avahi-daemon; students will need the numeric address." >&2
  fi
}

configure_hostname() {
  local name="$1"
  if [[ "$(hostname)" == "${name}" ]]; then
    return 0
  fi
  # Map the new name in /etc/hosts first, so sudo can still resolve this machine afterwards.
  if grep -qE '^127\.0\.1\.1[[:space:]]' /etc/hosts; then
    run_as_root sed -i -E "s/^127\.0\.1\.1[[:space:]].*/127.0.1.1\t${name}/" /etc/hosts
  else
    printf '127.0.1.1\t%s\n' "${name}" | run_as_root tee -a /etc/hosts >/dev/null
  fi
  if [[ -d /etc/cloud/cloud.cfg.d ]]; then
    # Keep cloud-init from restoring the first-boot hostname on the next reboot.
    printf 'preserve_hostname: true\n' | run_as_root tee /etc/cloud/cloud.cfg.d/99-bitcade-hostname.cfg >/dev/null
  fi
  run_as_root hostnamectl set-hostname "${name}"
  run_as_root systemctl restart avahi-daemon.service >/dev/null 2>&1 || true
}

# Wi-Fi power saving parks the radio between packets. Outgoing traffic barely notices,
# but incoming connections from student devices stall or time out.
disable_wifi_power_save() {
  local wireless iface found=0
  if command -v apt-get >/dev/null 2>&1; then
    run_as_root apt-get install -y iw
  fi
  for wireless in /sys/class/net/*/wireless; do
    [[ -e "${wireless}" ]] || continue
    found=1
    iface="$(basename "$(dirname "${wireless}")")"
    # iw lives in /usr/sbin, which is on root's PATH but not always on the installing user's.
    run_as_root iw dev "${iface}" set power_save off 2>/dev/null || echo "Warning: could not turn off Wi-Fi power saving on ${iface}." >&2
  done
  if [[ -d /etc/NetworkManager/conf.d ]]; then
    run_as_root tee /etc/NetworkManager/conf.d/bitcade-wifi-powersave.conf >/dev/null <<'CONF'
# Written by the Bitcade installer. Wi-Fi power saving delays or drops incoming
# connections, which makes the cabinet hard to reach from student devices.
# 2 turns power saving off for every Wi-Fi connection NetworkManager brings up.
[connection]
wifi.powersave = 2
CONF
    run_as_root systemctl reload NetworkManager.service >/dev/null 2>&1 || true
  elif [[ "${found}" == "1" ]]; then
    echo "Note: NetworkManager was not found, so Wi-Fi power saving stays off only until the next reboot." >&2
  fi
}

print_student_upload_urls() {
  local port suffix address
  port="$(run_as_root awk -F= '$1 == "BITCADE_PORT" { print $2 }' "${ENV_FILE}" | tail -n 1)"
  port="${port:-8080}"
  suffix=":${port}"
  if [[ "${port}" == "80" ]]; then
    suffix=""
  fi
  if systemctl is-active --quiet avahi-daemon.service 2>/dev/null; then
    printf '  http://%s.local%s/student\n' "$(hostname)" "${suffix}"
  fi
  for address in $(hostname -I 2>/dev/null); do
    [[ "${address}" == *:* ]] && continue
    printf '  http://%s%s/student\n' "${address}" "${suffix}"
  done
}

install_chromium() {
  if apt_package_has_candidate chromium-browser; then
    run_as_root apt-get install -y chromium-browser
  elif apt_package_has_candidate chromium; then
    run_as_root apt-get install -y chromium
  else
    echo "Warning: neither chromium-browser nor chromium is available from apt. Install Chromium manually before using kiosk mode." >&2
  fi
}

if command -v apt-get >/dev/null 2>&1; then
  run_as_root apt-get update
  run_as_root apt-get install -y python3 python3-venv python3-pip python3-pygame rsync nodejs npm avahi-daemon libnss-mdns
  install_chromium

  if [[ "${INSTALL_KIOSK}" == "1" ]]; then
    run_as_root apt-get install -y xserver-xorg xinit x11-xserver-utils x11-utils matchbox-window-manager unclutter
  fi
fi

enable_mdns
if [[ -n "${SET_HOSTNAME}" ]]; then
  configure_hostname "${SET_HOSTNAME}"
fi
if [[ "${WIFI_POWER_SAVE}" == "off" ]]; then
  disable_wifi_power_save
fi

if ! command -v pnpm >/dev/null 2>&1; then
  run_as_root npm install -g pnpm
fi

PNPM_BIN="$(command -v pnpm || true)"
if [[ -z "${PNPM_BIN}" ]]; then
  echo "Warning: pnpm was not found. Replit React/Vite imports will not build until pnpm is installed." >&2
  PNPM_BIN="pnpm"
fi

if [[ "${INSTALL_KIOSK}" == "1" ]]; then
  preflight_kiosk
fi

run_as_root install -d -o "${INSTALL_USER}" -g "${INSTALL_USER}" "${APP_ROOT}" "${VENV_DIR}" "${DATA_DIR}" "${DATA_DIR}/games" "${DATA_DIR}/uploads" "${DATA_DIR}/thumbnails" "${DATA_DIR}/logs" "${DATA_DIR}/chromium-profile"
run_as_root install -d "${ENV_DIR}"

run_as_user rsync -a --delete \
  --exclude .git \
  --exclude .venv \
  --exclude data \
  --exclude instance \
  --exclude __pycache__ \
  "${REPO_ROOT}/" "${APP_ROOT}/"

if [[ ! -f "${ENV_FILE}" ]]; then
  run_as_root tee "${ENV_FILE}" >/dev/null <<ENV
BITCADE_HOST=0.0.0.0
BITCADE_PORT=8080
BITCADE_DATA_DIR=${DATA_DIR}
BITCADE_DATABASE=${DATA_DIR}/bitcade.db
BITCADE_SECRET_KEY=$(python3 - <<'PY'
import secrets
print(secrets.token_urlsafe(32))
PY
)
BITCADE_MAX_UPLOAD_BYTES=262144000
BITCADE_IMPORT_COMMAND_TIMEOUT=600
BITCADE_SEED_SAMPLES=1
BITCADE_GAME_DISPLAY=:0
BITCADE_PYTHON_GAME_BIN=/usr/bin/python3
BITCADE_PNPM_BIN=${PNPM_BIN}
ENV
  run_as_root chmod 640 "${ENV_FILE}"
fi

run_as_user python3 -m venv "${VENV_DIR}"
run_as_user "${VENV_DIR}/bin/python" -m pip install -r "${APP_ROOT}/requirements.txt"

run_as_root tee "${SERVICE_FILE}" >/dev/null <<SERVICE
[Unit]
Description=Bitcade local arcade server
After=network.target

[Service]
Type=simple
User=${INSTALL_USER}
WorkingDirectory=${APP_ROOT}
EnvironmentFile=${ENV_FILE}
Environment=BITCADE_GAME_DISPLAY=:0
Environment=BITCADE_PYTHON_GAME_BIN=/usr/bin/python3
ExecStart=${VENV_DIR}/bin/python -m bitcade.app
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
SERVICE

if [[ "${INSTALL_KIOSK}" == "1" ]]; then
  run_as_root tee "${KIOSK_SERVICE_FILE}" >/dev/null <<SERVICE
[Unit]
Description=Bitcade local kiosk on tty1
After=bitcade.service systemd-user-sessions.service
Requires=bitcade.service
Conflicts=getty@tty1.service
StartLimitIntervalSec=60
StartLimitBurst=3

[Service]
User=${INSTALL_USER}
WorkingDirectory=${APP_ROOT}
Environment=BITCADE_URL=http://localhost:8080/play
Environment=CHROMIUM_USER_DATA_DIR=${DATA_DIR}/chromium-profile
Environment=BITCADE_XRANDR_MODE=${KIOSK_XRANDR_MODE}
${KIOSK_WINDOW_SIZE:+Environment=CHROMIUM_WINDOW_SIZE=${KIOSK_WINDOW_SIZE}}
TTYPath=/dev/tty1
TTYReset=yes
TTYVHangup=yes
TTYVTDisallocate=yes
StandardInput=tty
StandardOutput=journal
StandardError=journal
ExecStart=/usr/bin/startx ${APP_ROOT}/scripts/launch-kiosk.sh -- :0 -nocursor -nolisten tcp vt1
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
SERVICE
fi

run_as_root systemctl daemon-reload
run_as_root systemctl enable bitcade.service
run_as_root systemctl restart bitcade.service

if [[ "${INSTALL_KIOSK}" == "1" ]]; then
  run_as_root systemctl disable getty@tty1.service >/dev/null 2>&1 || true
  run_as_root systemctl enable bitcade-kiosk.service

  if [[ "${START_KIOSK_NOW}" == "1" ]]; then
    current_tty="$(tty 2>/dev/null || true)"
    if [[ "${current_tty}" == "/dev/tty1" ]]; then
      echo "Kiosk service enabled but not started because this installer is running on /dev/tty1. Reboot to enter kiosk mode." >&2
    else
      run_as_root systemctl restart bitcade-kiosk.service
    fi
  fi
fi

cat <<DONE
Bitcade installed.
App source: ${APP_ROOT}
Virtualenv: ${VENV_DIR}
Runtime data: ${DATA_DIR}
Environment: ${ENV_FILE}
Service: bitcade.service
Play URL: http://localhost:8080/play
Student upload (the cabinet's Student Upload page shows these too):
DONE
print_student_upload_urls

if [[ "${INSTALL_KIOSK}" == "1" ]]; then
  cat <<DONE
Kiosk service: bitcade-kiosk.service
Kiosk display: connected monitor on tty1
Kiosk start: reboot to enter kiosk mode, or run 'sudo systemctl start bitcade-kiosk.service' from SSH or another tty.
DONE
else
  cat <<DONE
Kiosk service was not installed. For Raspberry Pi OS Lite/headless installs with a connected monitor, rerun:
  BITCADE_INSTALL_KIOSK=1 ${REPO_ROOT}/scripts/install-pi.sh
or:
  ${REPO_ROOT}/scripts/install-pi.sh --with-kiosk
DONE
fi
