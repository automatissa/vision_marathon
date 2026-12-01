#!/usr/bin/env bash
# Installation sur le Raspberry Pi 5. À lancer une seule fois : ./install.sh
set -e
cd "$(dirname "$0")"

echo "== Paquets système"
sudo apt-get update
sudo apt-get install -y python3-venv libgl1 v4l-utils
# Nom du paquet différent selon la version de Raspberry Pi OS
sudo apt-get install -y libglib2.0-0t64 || sudo apt-get install -y libglib2.0-0

echo "== Environnement Python (dossier venv)"
python3 -m venv venv
venv/bin/pip install --upgrade pip
venv/bin/pip install -r requirements.txt
venv/bin/python -c "import flask, serial, cv2, rapidocr_onnxruntime, waitress; print('Dépendances OK')"

echo "== Droits sur le lecteur RFID et la caméra"
RELOG=0
for group in dialout video; do
  if ! id -nG "$USER" | grep -qw "$group"; then
    sudo usermod -aG "$group" "$USER"
    RELOG=1
  fi
done

echo
echo "Installation terminée."
if [ "$RELOG" = 1 ]; then
  echo "IMPORTANT : redémarre le Pi (sudo reboot) pour appliquer les droits, puis lance ./start.sh"
else
  echo "Lance maintenant : ./start.sh"
fi
