"""Chemins et réglages communs à Windows, Linux et Raspberry Pi.

Les réglages se changent dans l'application (page Réglages). Ils sont
enregistrés dans config.ini, à côté de l'application, et relus à chaque
utilisation : la plupart s'appliquent immédiatement.
"""
import configparser
import sys
import threading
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

DEFAULTS = {
    ('serveur', 'hote'): '127.0.0.1',
    ('serveur', 'port'): '5000',
    ('serveur', 'ouvrir_navigateur'): 'oui',
    ('rfid', 'port_serie'): 'auto',
    ('camera', 'camera'): 'auto',
    ('camera', 'lectures_confirmation'): '2',
    ('camera', 'zone'): '',
    ('camera', 'mode_lecture'): 'rapide',
    ('course', 'tour_minimum'): '10',
    ('course', 'absence'): '2',
    ('course', 'ignorer_depart'): '0',
    ('media', 'camera'): 'aucune',
    ('media', 'mode'): 'video',
    ('media', 'avant'): '2',
    ('media', 'apres'): '3',
    ('media', 'fps'): '15',
    ('media', 'qualite'): 'standard',
    ('media', 'dossier'): '',
    ('general', 'initialise'): 'non',
}

TEMPLATE = """\
; Réglages de Vision Marathon.
; Le plus simple est de les modifier dans l'application : page « Réglages ».

[serveur]
; 127.0.0.1 = seulement cet ordinateur ; 0.0.0.0 = accessible depuis le réseau
hote = {serveur.hote}
port = {serveur.port}
; Ouvrir le navigateur au lancement (oui / non)
ouvrir_navigateur = {serveur.ouvrir_navigateur}

[rfid]
; auto, ou COM3 (Windows), /dev/ttyUSB0 (Linux, Raspberry Pi)
port_serie = {rfid.port_serie}

[camera]
; auto, ou 0, 1, 2... ou /dev/video0 (Linux)
camera = {camera.camera}
; Lectures identiques avant de compter un dossard (1 pour des cyclistes rapides)
lectures_confirmation = {camera.lectures_confirmation}
; Zone analysée : x,y,largeur,hauteur en pixels. Vide = image entière.
zone = {camera.zone}
; rapide (recommandé : plus d'images analysées par seconde) ou precis
mode_lecture = {camera.mode_lecture}

[course]
; Temps minimum entre deux tours d'un même participant (secondes)
tour_minimum = {course.tour_minimum}
; Absence nécessaire devant l'antenne / la caméra avant un nouveau passage (secondes)
absence = {course.absence}
; Ignorer les détections pendant les N premières secondes (départ sur la ligne)
ignorer_depart = {course.ignorer_depart}

[media]
; Caméra vidéo / photos : aucune, dossards (même caméra que les dossards),
; ou 0, 1, 2... / /dev/v4l/by-id/... Se choisit dans la page Initialisation.
camera = {media.camera}
; video (photo + clip), photo (photo seule) ou off
mode = {media.mode}
; Secondes de vidéo avant et après le passage
avant = {media.avant}
apres = {media.apres}
; Images par seconde des clips
fps = {media.fps}
; standard (640x480) ou hd (1280x720)
qualite = {media.qualite}
; Dossier des vidéos et photos. Vide = dossier « medias » à côté de l'application.
dossier = {media.dossier}

[general]
; oui quand l'initialisation des caméras a été faite
initialise = {general.initialise}
"""

_lock = threading.Lock()
_values = dict(DEFAULTS)


def _render(values):
    flat = {f'{s}.{k}': v for (s, k), v in values.items()}
    text = TEMPLATE
    for key, value in flat.items():
        text = text.replace('{' + key + '}', value)
    return text


def load():
    """Lit config.ini (le crée avec les valeurs par défaut s'il n'existe pas)."""
    global _values
    values = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        parser = configparser.ConfigParser(inline_comment_prefixes=(';', '#'))
        try:
            parser.read(CONFIG_PATH, encoding='utf-8')
        except configparser.Error:
            parser = None                      # fichier abîmé : valeurs par défaut
        if parser is not None:
            for (section, key) in DEFAULTS:
                if parser.has_option(section, key):
                    values[(section, key)] = parser.get(section, key).strip()
    else:
        CONFIG_PATH.write_text(_render(values), encoding='utf-8')
    with _lock:
        _values = values


def save(updates):
    """updates : {(section, clé): valeur texte}. Écrit config.ini."""
    global _values
    with _lock:
        values = dict(_values)
        values.update({k: str(v).strip() for k, v in updates.items() if k in DEFAULTS})
        CONFIG_PATH.write_text(_render(values), encoding='utf-8')
        _values = values


def get(section, key):
    with _lock:
        return _values.get((section, key), '').strip()


def get_int(section, key, default):
    try:
        return int(get(section, key))
    except ValueError:
        return default


def get_float(section, key, default):
    try:
        return float(get(section, key).replace(',', '.'))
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
        return (x, y, w, h) if w > 0 and h > 0 else None
    except ValueError:
        return None


load()
