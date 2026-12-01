"""Lecture des numéros de dossard par caméra USB.

Partie redondante du chronométrage RFID : la caméra lit les numéros de
dossard et les envoie à app.py, qui compte les tours avec les mêmes règles
que le RFID. Un seul tour est enregistré si les deux systèmes voient le
même passage.

Ce module ne connaît pas la base de données : il appelle simplement
on_bib(numero, instant) pour chaque lecture confirmée.
"""
import glob
import os
import re
import sys
import threading
import time

import cv2
import numpy as np

import config

try:   # pas d'avertissements OpenCV répétés quand la caméra est débranchée
    cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
except AttributeError:
    pass

# Caméra, zone analysée et nombre de lectures se règlent dans l'application
# (page Réglages) : ils sont relus à chaque utilisation, voir config.py.
FRAME_WIDTH = 1280
FRAME_HEIGHT = 720
OCR_WIDTH = 960           # l'image est réduite à cette largeur avant OCR (plus rapide)
OCR_MIN_SCORE = 0.70      # confiance minimale de l'OCR (0 à 1)
BIB_MIN_DIGITS = 1
BIB_MAX_DIGITS = 5        # dossards de 1 à 99999
CONFIRM_WINDOW = 3.0      # fenêtre (secondes) pour les lectures de confirmation
PREVIEW_WIDTH = 640       # largeur de l'aperçu affiché dans la page
PREVIEW_FPS = 5           # images par seconde de l'aperçu (bas pour ménager le Pi)

_camera = None            # caméra active, pour l'aperçu
_overlay = {'time': 0.0, 'items': []}   # dernières détections OCR à dessiner
_overlay_lock = threading.Lock()
reconnect = threading.Event()   # demander à la caméra de se rouvrir (changement de réglage)
stop = threading.Event()        # arrêter la caméra (redémarrage de l'appli)

_DIGITS = re.compile(rf'\d{{{BIB_MIN_DIGITS},{BIB_MAX_DIGITS}}}')

# Taille d'analyse de la détection de texte (côté le plus petit, en pixels).
# Mesuré sur 240 dossards simulés : « rapide » lit 93 % des images contre 94 %
# en « précis », mais va 1,6 à 1,8 fois plus vite. Plus d'images analysées
# pendant le passage d'un coureur = plus de chances de lire son dossard.
READ_MODES = {'rapide': 544, 'precis': 736}

_is_registered = lambda bib: None   # fourni par app.py : le dossard est-il inscrit ?
_rate = {'value': 0.0}              # images analysées par seconde (moyenne glissante)


def confirm_reads():
    return min(max(config.get_int('camera', 'lectures_confirmation', 2), 1), 5)


def read_mode():
    mode = config.get('camera', 'mode_lecture')
    return mode if mode in READ_MODES else 'rapide'


def ocr_rate():
    """Images analysées par seconde (0 si la caméra ne tourne pas)."""
    if time.monotonic() - _rate.get('last', 0) > 3:
        return 0.0
    return round(_rate['value'], 1)


def set_det_size(engine, size):
    """Règle la taille d'analyse de la détection. Fonctionne avec toutes les
    versions de RapidOCR (l'option du constructeur n'existe pas partout) :
    on cherche l'objet qui porte ce réglage dans le moteur."""
    seen, stack, found = set(), [(engine, 0)], 0
    while stack:
        obj, depth = stack.pop()
        if id(obj) in seen or depth > 4:
            continue
        seen.add(id(obj))
        if hasattr(obj, 'limit_side_len') and hasattr(obj, 'limit_type'):
            obj.limit_side_len = size
            found += 1
        children = list(obj) if isinstance(obj, (list, tuple)) else list(getattr(obj, '__dict__', {}).values())
        for child in children:
            if isinstance(child, (list, tuple)) or (hasattr(child, '__dict__') and not isinstance(child, type)):
                stack.append((child, depth + 1))
    return found


def one_digit_apart(a, b):
    """2495 / 2485 : même longueur, un seul chiffre différent (erreur de lecture typique)."""
    return len(a) == len(b) and a != b and sum(x != y for x, y in zip(a, b)) == 1


def roi():
    return config.get_roi()


def find_camera():
    """Sur le Pi 5, /dev/video0 n'est pas forcément la caméra USB (le Pi crée
    ses propres périphériques vidéo). On cherche donc la caméra USB par son nom."""
    chosen = config.get_camera()
    if chosen is not None:
        return os.path.realpath(chosen) if isinstance(chosen, str) else chosen
    if sys.platform.startswith('linux'):
        usb = sorted(glob.glob('/dev/v4l/by-id/usb-*-video-index0'))
        if usb:
            return os.path.realpath(usb[0])
    return 0


def list_cameras():
    """Caméras proposées dans la page Réglages : [{'value', 'label'}]."""
    cameras = []
    if sys.platform.startswith('linux'):
        # Chemins /dev/v4l/by-id : ne changent pas quand on rebranche la caméra.
        for path in sorted(glob.glob('/dev/v4l/by-id/usb-*-video-index0')):
            dev = os.path.realpath(path)
            name_file = f'/sys/class/video4linux/{os.path.basename(dev)}/name'
            try:
                name = open(name_file, encoding='utf-8').read().strip()
            except OSError:
                name = os.path.basename(path)
            cameras.append({'value': path, 'label': f'{name} ({dev})'})
    else:
        # Windows : OpenCV ne donne pas le nom des caméras, seulement leur numéro.
        cameras = [{'value': str(i), 'label': f'Caméra {i}' + (
            ' (souvent la webcam intégrée d\'un PC portable)' if i == 0 else '')}
            for i in range(4)]
    return cameras


def frame_size():
    """(largeur, hauteur) de l'image caméra actuelle, ou None."""
    frame = _camera.frame if _camera is not None else None
    return (frame.shape[1], frame.shape[0]) if frame is not None else None


def camera_backend():
    """Pilote vidéo adapté au système : V4L2 sous Linux, DirectShow sous
    Windows (s'ouvre vite et accepte le format MJPG des caméras USB)."""
    if sys.platform.startswith('linux'):
        return cv2.CAP_V4L2
    if sys.platform == 'win32':
        return cv2.CAP_DSHOW
    return cv2.CAP_ANY


def normalize_bib(value):
    """'0042', ' 42 ' -> '42'. Retourne None si ce n'est pas un dossard valide."""
    text = str(value or '').replace(' ', '').strip()
    if not _DIGITS.fullmatch(text):
        return None
    return str(int(text))


def bibs_from_ocr(result, min_score=OCR_MIN_SCORE):
    """Extrait les numéros de dossard d'un résultat RapidOCR."""
    bibs = set()
    for item in result or []:
        _box, text, score = item[0], item[1], float(item[2])
        if score < min_score:
            continue
        bib = normalize_bib(text)
        if bib is not None:
            bibs.add(bib)
    return bibs


class BibConfirmer:
    """Évite les fausses lectures : un numéro doit être lu N fois (réglage
    « lectures de confirmation ») dans CONFIRM_WINDOW secondes avant d'être transmis.

    Le premier signalement d'un passage utilise l'instant de la PREMIÈRE
    lecture, pour que le temps du tour soit le plus juste possible."""

    def __init__(self, reads=None, window=CONFIRM_WINDOW):
        self.fixed_reads = reads    # None = réglage de l'application, relu à chaque fois
        self.window = window
        self.seen = {}          # dossard -> liste des instants récents
        self.confirmed = {}     # dossard -> instant de la dernière lecture confirmée

    @property
    def reads(self):
        return self.fixed_reads or confirm_reads()

    def add(self, bib, now):
        """Retourne l'instant à signaler, ou None si pas encore confirmé."""
        if len(self.seen) > 1000:   # oublie les vieux numéros (fausses lectures)
            self.seen = {b: t for b, t in self.seen.items() if now - t[-1] <= self.window}
            self.confirmed = {b: t for b, t in self.confirmed.items() if now - t <= self.window}
        times = [t for t in self.seen.get(bib, []) if now - t <= self.window]
        times.append(now)
        self.seen[bib] = times
        last = self.confirmed.get(bib)
        if last is not None and now - last <= self.window:
            self.confirmed[bib] = now
            return now                      # passage déjà confirmé : on continue de signaler
        if len(times) >= self.reads and not self.ambiguous(bib, now):
            self.confirmed[bib] = now
            return times[0]                 # nouveau passage : instant de la 1re lecture
        return None

    def ambiguous(self, bib, now):
        """Protection contre les erreurs de lecture (ex. 2495 lu 2485) : si un
        numéro à un chiffre près a aussi été lu pendant ce passage, il faut une
        lecture de plus que d'habitude ET plus de lectures que cet autre numéro."""
        count = len(self.seen.get(bib, []))
        for other, times in self.seen.items():
            if one_digit_apart(bib, other):
                recent = sum(1 for t in times if now - t <= self.window)
                if recent and (count < self.reads + 1 or count <= recent):
                    return True
        return False


class Camera:
    """Lit la caméra en continu et garde seulement l'image la plus récente,
    pour que l'OCR travaille toujours sur ce qui se passe maintenant."""

    def __init__(self, on_status):
        self._report = on_status
        self.status = 'Initialisation'
        self.cond = threading.Condition()
        self.frame = None
        self.frame_time = 0.0

    def on_status(self, text):
        self.status = text
        self._report(text)

    def run(self):
        while not stop.is_set():
            reconnect.clear()
            device = find_camera()
            cap = cv2.VideoCapture(device, camera_backend())
            cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*'MJPG'))
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, FRAME_WIDTH)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, FRAME_HEIGHT)
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            if not cap.isOpened():
                cap.release()
                self.on_status(f'Déconnectée : caméra {device} introuvable')
                reconnect.wait(2)          # réessaie dans 2 s, ou tout de suite si le réglage change
                continue
            self.on_status(f'Connectée ({device})')
            while True:
                if reconnect.is_set() or stop.is_set():   # autre caméra choisie / arrêt
                    with self.cond:
                        self.frame = None
                    break
                ok, frame = cap.read()
                now = time.monotonic()
                if not ok:
                    self.on_status('Déconnectée : plus d’image')
                    with self.cond:
                        self.frame = None    # l'aperçu affiche « Aucune image »
                    break
                with self.cond:
                    self.frame, self.frame_time = frame, now
                    self.cond.notify()
            cap.release()
            if not reconnect.is_set():
                reconnect.wait(2)
        self.on_status('Arrêtée')

    def next_frame(self, after):
        """Attend une image plus récente que `after`."""
        with self.cond:
            self.cond.wait_for(lambda: self.frame_time > after, timeout=1.0)
            return self.frame, self.frame_time


def clamped_roi(frame):
    """Zone analysée, limitée à l'image (si on change de caméra, l'ancienne
    zone peut dépasser). None = image entière."""
    zone = roi()
    if zone is None:
        return None
    fh, fw = frame.shape[:2]
    x, y, w, h = zone
    x, y = min(max(x, 0), fw - 1), min(max(y, 0), fh - 1)
    w, h = min(w, fw - x), min(h, fh - y)
    return (x, y, w, h) if w >= 20 and h >= 20 else None


def prepare(frame, use_zone=True):
    """Retourne (image pour l'OCR, échelle, décalage) : l'échelle et le décalage
    servent à replacer les détections sur l'image complète pour l'aperçu."""
    ox = oy = 0
    zone = clamped_roi(frame) if use_zone else None
    if zone is not None:
        ox, oy, w, h = zone
        frame = frame[oy:oy + h, ox:ox + w]
    height, width = frame.shape[:2]
    scale = 1.0
    if width > OCR_WIDTH:
        scale = width / OCR_WIDTH
        frame = cv2.resize(frame, (OCR_WIDTH, int(height * OCR_WIDTH / width)))
    return frame, scale, (ox, oy)


def remember_detections(result, scale, offset, frame_time):
    """Garde les textes lus (et leur position) pour les dessiner sur l'aperçu."""
    items = []
    for item in result or []:
        box, text, score = item[0], item[1], float(item[2])
        pts = (np.array(box, dtype=np.float32) * scale + offset).astype(np.int32)
        bib = normalize_bib(text) if score >= OCR_MIN_SCORE else None
        if bib is None:
            kind = 'other'
        else:
            kind = 'unregistered' if _is_registered(bib) is False else 'bib'
        label = f'{bib} {score:.2f}' if bib else text
        items.append((pts, label, kind))
    with _overlay_lock:
        _overlay['time'], _overlay['items'] = frame_time, items


def preview_jpeg():
    """Image JPEG de l'aperçu : image caméra réduite, zone analysée (ROI) en
    bleu, dossards lus en vert, autres textes détectés en gris."""
    frame = _camera.frame if _camera is not None else None
    if frame is None:
        img = np.full((360, PREVIEW_WIDTH, 3), 45, np.uint8)
        cv2.putText(img, "Aucune image", (200, 190), cv2.FONT_HERSHEY_SIMPLEX,
                    1.0, (200, 200, 200), 2)
    else:
        h, w = frame.shape[:2]
        s = PREVIEW_WIDTH / w
        img = cv2.resize(frame, (PREVIEW_WIDTH, int(h * s)))
        zone = clamped_roi(frame)
        if zone is not None:
            x, y, rw, rh = zone
            cv2.rectangle(img, (int(x * s), int(y * s)),
                          (int((x + rw) * s), int((y + rh) * s)), (255, 120, 0), 2)
        with _overlay_lock:
            fresh = time.monotonic() - _overlay['time'] < 1.5
            items = list(_overlay['items']) if fresh else []
        for pts, text, kind in items:
            pts = (pts * s).astype(np.int32)
            # vert : dossard inscrit ; orange : numéro lu mais pas inscrit
            # (souvent une erreur de lecture) ; gris : autre texte, ignoré
            color = {'bib': (60, 200, 60), 'unregistered': (0, 150, 255)}.get(kind, (170, 170, 170))
            cv2.polylines(img, [pts], True, color, 2)
            x, y = pts[:, 0].min(), max(pts[:, 1].min() - 8, 16)
            cv2.putText(img, text, (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX,
                        0.7, color, 2)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return buf.tobytes()


def ocr_worker(camera, on_bib, on_status):
    try:
        from rapidocr_onnxruntime import RapidOCR
        engine = RapidOCR()
    except Exception as exc:                # dépendance absente : le RFID continue seul
        on_status(f'OCR indisponible : {exc}')
        return
    confirmer = BibConfirmer()
    last_time = 0.0
    ocr_error = False
    mode = None
    while not stop.is_set():
        if read_mode() != mode:             # mode rapide / précis changé dans Réglages
            mode = read_mode()
            set_det_size(engine, READ_MODES[mode])
        frame, frame_time = camera.next_frame(last_time)
        if frame is None or frame_time <= last_time:
            continue
        last_time = frame_time
        started = time.monotonic()
        if started - _rate.get('last', 0) > 3:
            _rate['value'] = 0.0
        if _rate.get('last'):
            interval = max(started - _rate['last'], 1e-3)
            _rate['value'] = 1 / interval if not _rate['value'] else 0.8 * _rate['value'] + 0.2 / interval
        _rate['last'] = started
        try:
            image, scale, offset = prepare(frame)
            result, _ = engine(image)
        except Exception as exc:
            ocr_error = True
            on_status(f'Erreur OCR : {exc}')
            continue
        if ocr_error:                       # l'OCR refonctionne : on remet l'état normal
            ocr_error = False
            on_status(camera.status)
        remember_detections(result, scale, offset, frame_time)
        for bib in bibs_from_ocr(result):
            instant = confirmer.add(bib, frame_time)
            if instant is not None:
                on_bib(bib, instant)


def selftest():
    """Vérifie que l'OCR fonctionne (modèles présents, bibliothèques chargées)
    sur une image de dossard dessinée. Utilisé par : app --selftest"""
    from rapidocr_onnxruntime import RapidOCR
    img = np.full((360, 640, 3), 110, np.uint8)
    cv2.rectangle(img, (180, 90), (460, 270), (255, 255, 255), -1)
    cv2.putText(img, '1042', (205, 225), cv2.FONT_HERSHEY_DUPLEX, 3.0, (0, 0, 0), 7)
    image, _, _ = prepare(img, use_zone=False)
    engine = RapidOCR()
    ok = True
    for mode, size in READ_MODES.items():
        found = set_det_size(engine, size)
        bibs = bibs_from_ocr(engine(image)[0])
        print(f'OCR mode {mode} : {sorted(bibs)} (attendu : 1042), réglage appliqué : {found > 0}')
        ok &= '1042' in bibs and found > 0
    return ok


def start(on_bib, on_status=lambda s: None, is_registered=None):
    """Lance la caméra et l'OCR en arrière-plan.

    on_bib(dossard: str, instant: float)  instant = time.monotonic() de l'image
    on_status(texte: str)                 état de la caméra pour l'interface
    is_registered(dossard) -> bool        pour colorer l'aperçu (inscrit ou non)
    """
    global _camera, _camera_thread, _is_registered
    if is_registered is not None:
        _is_registered = is_registered
    camera = _camera = Camera(on_status)
    _camera_thread = threading.Thread(target=camera.run, daemon=True, name='camera')
    _camera_thread.start()
    threading.Thread(target=ocr_worker, args=(camera, on_bib, on_status),
                     daemon=True, name='ocr').start()


_camera_thread = None


def shutdown(timeout=3.0):
    """Libère la caméra (avant un redémarrage de l'application)."""
    stop.set()
    reconnect.set()
    if _camera_thread is not None:
        _camera_thread.join(timeout)
