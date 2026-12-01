"""Chemins et réglages communs à Windows, Linux et Raspberry Pi.

Les réglages sont dans config.ini (créé automatiquement au premier
lancement), à côté de l'application : on peut les changer sans toucher
au code, y compris dans la version téléchargée (release).
"""
import configparser
import sys
from pathlib import Path

FROZEN = getattr(sys, 'frozen', False)   # True dans la version release (PyInstaller)

# Dossier des données (base, config.ini) : à côté de l'exécutable en release,
# à côté du code sinon.
DATA_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).parent
# Dossier des ressources fournies avec l'appli (templates).
RESOURCE_DIR = Path(getattr(sys, '_MEIPASS', Path(__file__).parent))

_version_file = RESOURCE_DIR / 'VERSION'     # écrit par la construction des releases
VERSION = _version_file.read_text().strip() if _version_file.exists() else 'dev'

DB_PATH = DATA_DIR / 'competition.db'
CONFIG_PATH = DATA_DIR / 'config.ini'

DEFAULT_CONFIG = """\
; Réglages de Vision Marathon. Redémarrer l'application après modification.

[serveur]
; 127.0.0.1 = seulement cet ordinateur.
; 0.0.0.0   = accessible depuis les autres appareils du réseau (téléphone, PC).
hote = 127.0.0.1
port = 5000
; Ouvrir le navigateur automatiquement au lancement (oui / non)
ouvrir_navigateur = oui

[rfid]
; auto = détection automatique du lecteur USB.
; Sinon : COM3 (Windows) ou /dev/ttyUSB0 (Linux, Raspberry Pi)
port_serie = auto

[camera]
; auto = première caméra USB sous Linux, caméra 0 sous Windows.
; Sinon : 0, 1, 2... (sur un PC portable, 0 est souvent la webcam intégrée :
; mettre 1 pour la caméra USB) ou /dev/video0 sous Linux.
camera = auto
; Nombre de lectures identiques avant de compter un dossard (1 pour des cyclistes rapides)
lectures_confirmation = 2
; Zone de l'image à analyser : x,y,largeur,hauteur (en pixels). Vide = image entière.
zone =
"""


def load():
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(DEFAULT_CONFIG, encoding='utf-8')
    parser = configparser.ConfigParser(inline_comment_prefixes=(';', '#'))
    parser.read_string(DEFAULT_CONFIG)                       # valeurs par défaut
    parser.read(CONFIG_PATH, encoding='utf-8')               # puis celles de l'utilisateur
    return parser


_cfg = load()


def get(section, key):
    return _cfg.get(section, key, fallback='').strip()


def get_int(section, key, default):
    try:
        return int(get(section, key))
    except ValueError:
        return default


def get_bool(section, key):
    return get(section, key).lower() in ('oui', 'yes', 'true', '1')


def get_camera():
    """None (auto), un numéro (0, 1...) ou un chemin (/dev/video0)."""
    value = get('camera', 'camera')
    if not value or value.lower() == 'auto':
        return None
    return int(value) if value.isdigit() else value


def get_roi():
    value = get('camera', 'zone')
    try:
        x, y, w, h = (int(v) for v in value.split(','))
        return (x, y, w, h)
    except ValueError:
        return None
