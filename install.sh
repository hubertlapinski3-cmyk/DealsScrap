#!/usr/bin/env bash
# Installs the Telegram bot on a Linux computer and starts it at every boot. Guide: INSTALLATION.md
# Safe to run again: it updates the packages and keeps .env and data/.
set -euo pipefail
cd "$(dirname "$(readlink -f "$0")")"
DIR=$PWD
SERVICE=dealsscrap

say() { printf '\n== %s\n' "$*"; }
die() { printf '\nERREUR : %s\n' "$*" >&2; exit 1; }
trap 'printf "\nL'\''installation s'\''est arrêtée à la ligne %s. Copie les dernières lignes ci-dessus (sans le token).\n" "$LINENO" >&2' ERR

SUDO=""
if [ "$(id -u)" -ne 0 ]; then
  command -v sudo >/dev/null || die "la commande sudo manque. Voir la partie Problèmes de INSTALLATION.md."
  SUDO=sudo
fi
case "$(uname -m)" in
  x86_64 | aarch64 | arm64) ;;
  *) echo "Processeur $(uname -m) : la lecture des photos ne sera peut-être pas disponible." ;;
esac

say "1/5 Programmes du système (ton mot de passe Linux peut être demandé)"
if command -v apt-get >/dev/null; then
  $SUDO apt-get update -qq
  $SUDO env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv ca-certificates libgl1 libglib2.0-0 >/dev/null
elif command -v dnf >/dev/null; then
  $SUDO dnf install -y -q python3 python3-pip ca-certificates mesa-libGL glib2
elif command -v pacman >/dev/null; then
  $SUDO pacman -S --needed --noconfirm python ca-certificates libglvnd glib2
elif command -v zypper >/dev/null; then
  $SUDO zypper --non-interactive install python3 python3-pip ca-certificates Mesa-libGL1 libglib-2_0-0
else
  die "système non reconnu : il faut Debian, Ubuntu, Mint, Raspberry Pi OS, Fedora, Arch ou openSUSE."
fi

say "2/5 Python et le bot (plusieurs minutes, environ 1 Go)"
# uv brings its own Python 3.12, so the version of the system does not matter.
export UV_PYTHON_INSTALL_DIR="$DIR/.tools/python" UV_LINK_MODE=copy
[ -x .tools/bin/pip ] || python3 -m venv .tools
.tools/bin/pip install -q --disable-pip-version-check --upgrade uv
if ! .venv/bin/python -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
  .tools/bin/uv venv -q --clear --python 3.12 --python-preference only-managed .venv
fi
PHOTOS=1
if ! .tools/bin/uv pip install -q --python .venv/bin/python -e '.[photos]'; then
  PHOTOS=0
  echo "La lecture des photos n'a pas pu être installée. Le reste du bot fonctionne."
  .tools/bin/uv pip install -q --python .venv/bin/python -e .
fi
mkdir -p data

say "3/5 Modèle pour comparer les photos (environ 350 Mo)"
export HF_HOME="$DIR/data/models" FASTEMBED_CACHE_PATH="$DIR/data/models"
if [ "$PHOTOS" = 1 ]; then
  .venv/bin/python scripts/load_photo_model.py ||
    echo "Modèle non chargé maintenant. Le bot réessaiera à la première photo."
fi

say "4/5 Connexion à Telegram"
HAS_SYSTEMD=0
[ -d /run/systemd/system ] && HAS_SYSTEMD=1
# Two programs cannot read the same bot at once.
[ "$HAS_SYSTEMD" = 0 ] || $SUDO systemctl stop "$SERVICE" 2>/dev/null || true
.venv/bin/python scripts/setup_bot.py || exit 1
.venv/bin/python -m miele_monitor --check

say "5/5 Démarrage automatique"
if [ "$HAS_SYSTEMD" = 0 ]; then
  echo "Ce système n'utilise pas systemd. Lance le bot à la main :"
  echo "  cd '$DIR' && .venv/bin/python -m miele_monitor"
  exit 0
fi
$SUDO tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<UNIT
[Unit]
Description=DealsScrap Telegram bot
Wants=network-online.target
After=network-online.target

[Service]
User=$(id -un)
WorkingDirectory=$DIR
Environment=TZ=Europe/Brussels
Environment=PYTHONUNBUFFERED=1
Environment="HF_HOME=$DIR/data/models"
Environment="FASTEMBED_CACHE_PATH=$DIR/data/models"
ExecStart="$DIR/.venv/bin/python" -m miele_monitor
Restart=always
RestartSec=30
TimeoutStopSec=40
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
UNIT
$SUDO systemctl daemon-reload
$SUDO systemctl enable -q "$SERVICE"
$SUDO systemctl restart "$SERVICE"
sleep 5
systemctl is-active -q "$SERVICE" || die "le bot n'a pas démarré. Détails : journalctl -u $SERVICE -n 30"
echo
echo "Terminé. Le bot tourne et redémarre tout seul avec l'ordinateur. Envoie /status dans Telegram pour vérifier."
