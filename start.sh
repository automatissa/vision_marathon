#!/usr/bin/env bash
# Lancement du chronométrage (Linux, Raspberry Pi) : ./start.sh   (Ctrl+C pour arrêter)
# Le lecteur RFID et la caméra sont détectés automatiquement ; leur état
# s'affiche dans la page. Réglages : config.ini (créé au premier lancement).
cd "$(dirname "$0")"

if [ ! -x venv/bin/python ]; then
  echo "Lance d'abord ./install.sh"
  exit 1
fi

exec venv/bin/python app.py
