#!/usr/bin/env bash
# Lancement du chronométrage : ./start.sh   (Ctrl+C pour arrêter)
cd "$(dirname "$0")"

if [ ! -x venv/bin/python ]; then
  echo "Lance d'abord ./install.sh"
  exit 1
fi

if [ -e /dev/ttyUSB0 ]; then
  echo "Lecteur RFID : trouvé (/dev/ttyUSB0)"
else
  echo "Lecteur RFID : NON TROUVÉ (/dev/ttyUSB0). Vérifie le câble USB."
fi

CAM=$(ls /dev/v4l/by-id/ 2>/dev/null | grep -i '^usb-.*video-index0' | head -1)
if [ -n "$CAM" ]; then
  echo "Caméra USB   : trouvée ($CAM)"
else
  echo "Caméra USB   : NON TROUVÉE. Vérifie le câble USB."
fi

echo
echo "Ouvre http://127.0.0.1:5000 dans le navigateur du Pi."
echo
export OPENCV_LOG_LEVEL=ERROR   # évite les avertissements répétés si la caméra est débranchée
exec venv/bin/python app.py
