#!/usr/bin/env bash
#
# Install (or remove) the CPUInfo Screen systemd service on ANY device.
#
# Unlike the old hardcoded unit, this auto-detects the invoking user/group, the
# repo location, the python3 interpreter, and the group that owns the GPIO
# character device — so it is not tied to the "pi" user or Raspberry Pi OS.
#
# Usage:
#   ./install.sh                       install + enable + start (asks for sudo)
#   ./install.sh --user alice          install to run as a specific user
#   ./install.sh --interval 3          seconds per page (default 5)
#   ./install.sh --no-start            install + enable but don't start now
#   ./install.sh --uninstall           stop, disable and remove the service
#   ./install.sh -- --rotate --contrast 0xB8
#                                      pass extra args to `cpuinfo_screen.py cycle`
#
set -euo pipefail

SERVICE_NAME="cpuinfo-screen.service"
REPO_DIR="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
TEMPLATE="$REPO_DIR/cpuinfo-screen.service.in"
SCRIPT="$REPO_DIR/cpuinfo_screen.py"
DEST="/etc/systemd/system/$SERVICE_NAME"

# ---- defaults / arg parsing ------------------------------------------------
TARGET_USER=""
INTERVAL="5"
DO_START=1
UNINSTALL=0
EXTRA_ARGS=()

while [ $# -gt 0 ]; do
  case "$1" in
    --user)      TARGET_USER="$2"; shift 2 ;;
    --interval)  INTERVAL="$2"; shift 2 ;;
    --no-start)  DO_START=0; shift ;;
    --uninstall) UNINSTALL=1; shift ;;
    --)          shift; EXTRA_ARGS=("$@"); break ;;
    -h|--help)   sed -n '3,20p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

# Remember who called us BEFORE we re-exec through sudo (sudo sets SUDO_USER).
INVOKER="${SUDO_USER:-$(id -un)}"

# ---- re-exec as root if needed ---------------------------------------------
if [ "$(id -u)" -ne 0 ]; then
  echo ">> Need root to write $DEST and manage systemd; elevating with sudo..."
  exec sudo "$(readlink -f "$0")" "$@"
fi

# ---- uninstall path --------------------------------------------------------
if [ "$UNINSTALL" -eq 1 ]; then
  systemctl disable --now "$SERVICE_NAME" 2>/dev/null || true
  rm -f "$DEST"
  systemctl daemon-reload
  echo ">> Removed $SERVICE_NAME"
  exit 0
fi

# ---- resolve user / group --------------------------------------------------
[ -n "$TARGET_USER" ] || TARGET_USER="$INVOKER"
if ! id "$TARGET_USER" >/dev/null 2>&1; then
  echo "!! User '$TARGET_USER' does not exist" >&2; exit 1
fi
TARGET_GROUP="$(id -gn "$TARGET_USER")"

# ---- resolve python --------------------------------------------------------
PYTHON="$(command -v python3 || true)"
[ -n "$PYTHON" ] || { echo "!! python3 not found in PATH" >&2; exit 1; }

# ---- sanity: files present -------------------------------------------------
[ -f "$TEMPLATE" ] || { echo "!! Missing template: $TEMPLATE" >&2; exit 1; }
[ -f "$SCRIPT" ]   || { echo "!! Missing script: $SCRIPT" >&2; exit 1; }

# ---- detect the group that owns the GPIO device ----------------------------
# lgpio drives /dev/gpiochip*; grant the service that group so it needs no sudo.
GPIO_GROUP=""
for dev in /dev/gpiochip*; do
  [ -e "$dev" ] || continue
  g="$(stat -c '%G' "$dev" 2>/dev/null || true)"
  if [ -n "$g" ] && [ "$g" != "root" ] && [ "$g" != "UNKNOWN" ]; then
    GPIO_GROUP="$g"; break
  fi
done
# Fallback: a conventional "gpio" group if it exists.
if [ -z "$GPIO_GROUP" ] && getent group gpio >/dev/null 2>&1; then
  GPIO_GROUP="gpio"
fi

# ---- optional dependency check (warn only) ---------------------------------
if ! "$PYTHON" -c "import lgpio, PIL" >/dev/null 2>&1; then
  echo "!! Warning: python modules 'lgpio' and/or 'PIL' not importable by $PYTHON"
  echo "   On Debian/RPi OS:  sudo apt install -y python3-lgpio python3-pil"
fi

# ---- render the unit -------------------------------------------------------
EXEC_ARGS="cycle --interval $INTERVAL"
if [ "${#EXTRA_ARGS[@]}" -gt 0 ]; then
  EXEC_ARGS="$EXEC_ARGS ${EXTRA_ARGS[*]}"
fi

if [ -n "$GPIO_GROUP" ]; then
  supp_sed=(-e "s|@SUPPLEMENTARY@|SupplementaryGroups=$GPIO_GROUP|")
else
  supp_sed=(-e "/@SUPPLEMENTARY@/d")
fi

sed \
  -e "s|@USER@|$TARGET_USER|g" \
  -e "s|@GROUP@|$TARGET_GROUP|g" \
  -e "s|@PYTHON@|$PYTHON|g" \
  -e "s|@SCRIPT@|$SCRIPT|g" \
  -e "s|@WORKDIR@|$REPO_DIR|g" \
  -e "s|@EXEC_ARGS@|$EXEC_ARGS|g" \
  "${supp_sed[@]}" \
  "$TEMPLATE" > "$DEST"

echo ">> Wrote $DEST"
echo "   User=$TARGET_USER  Group=$TARGET_GROUP  GPIO group=${GPIO_GROUP:-<none>}"
echo "   ExecStart=$PYTHON $SCRIPT $EXEC_ARGS"

# ---- enable / start --------------------------------------------------------
systemctl daemon-reload
systemctl enable "$SERVICE_NAME" >/dev/null
if [ "$DO_START" -eq 1 ]; then
  systemctl restart "$SERVICE_NAME"
  echo ">> Enabled and started. Status:"
  systemctl --no-pager --lines=0 status "$SERVICE_NAME" || true
else
  echo ">> Enabled (start on boot). Start now with: sudo systemctl start $SERVICE_NAME"
fi
