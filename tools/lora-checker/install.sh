#!/usr/bin/env bash
# Installation de lora-checker sur un Raspberry Pi (testé pour Raspberry Pi OS Bookworm ; Pi 4 et Pi 5).
# Usage : ./install.sh        (demande le mot de passe sudo ; relançable sans risque)
set -euo pipefail
cd "$(dirname "$0")"

echo "== lora-checker : installation =="

if ! grep -qiE "raspberry|BCM" /proc/cpuinfo 2>/dev/null; then
  echo "Ce script est prévu pour un Raspberry Pi. Pour tester l'outil sur un autre ordinateur :"
  echo "  python3 -m venv .venv && . .venv/bin/activate && pip install cryptography && python3 lora_checker.py selftest"
  exit 1
fi

echo "-- 1/5 Paquets système (Python, SPI, GPIO, cryptographie)"
sudo apt-get update
sudo apt-get install -y python3 python3-spidev python3-gpiozero python3-cryptography
# lgpio sur Bookworm ; à défaut RPi.GPIO sur les systèmes plus anciens
sudo apt-get install -y python3-lgpio || sudo apt-get install -y python3-rpi.gpio

echo "-- 2/5 Activation du bus SPI (nécessaire pour parler au HAT)"
if command -v raspi-config >/dev/null 2>&1; then
  sudo raspi-config nonint do_spi 0
else
  echo "   raspi-config introuvable : active le SPI à la main (sudo raspi-config > Interface Options > SPI)."
fi

echo "-- 3/5 Droits d'accès au SPI et aux GPIO pour l'utilisateur $USER"
sudo usermod -aG spi,gpio "$USER" || true

echo "-- 4/5 Auto-test de l'outil (sans le HAT)"
python3 lora_checker.py selftest

echo "-- 5/5 Clés de test (keys.env) : créées si absentes, puis affichées pour vérification"
python3 lora_checker.py init-keys

NEED_REBOOT=0
if [ ! -e /dev/spidev0.1 ]; then NEED_REBOOT=1; fi
if ! id -nG "$USER" | grep -qw spi; then NEED_REBOOT=1; fi

echo
if [ "$NEED_REBOOT" = "1" ]; then
  echo "==> INSTALLÉ, mais il faut REDÉMARRER le Raspberry Pi une fois (le SPI et les droits ne sont pris en compte qu'après) :"
  echo "      sudo reboot"
  echo "    Ensuite, avec le HAT enfiché et l'antenne branchée :"
else
  echo "==> INSTALLÉ. Avec le HAT enfiché et l'antenne branchée :"
fi
echo "      cd $(pwd)"
echo "      python3 lora_checker.py radio                       # test du HAT seul"
echo "      python3 lora_checker.py check --keys keys.env       # écoute le camion"
