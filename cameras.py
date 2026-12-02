"""Caméras USB communes à la lecture des dossards (vision.py) et à la
caméra vidéo / photos (media.py).

Chaque caméra tourne dans son propre fil d'exécution et garde l'image la plus
récente. Pendant l'initialisation, toutes les caméras sont mises en pause
(libérées) pour pouvoir prendre une photo de chacune et choisir leur rôle.
"""
import glob
import os
import sys
import threading
import time

import cv2

try:   # pas d'avertissements OpenCV répétés quand une caméra est débranchée
    cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
except AttributeError:
    pass

paused = threading.Event()   # initialisation en cours : caméras libérées
# Ouvrir deux caméras en même temps depuis deux fils peut bloquer certains
# pilotes (DirectShow sous Windows) : on les ouvre l'une après l'autre.
_open_lock = threading.Lock()
CAPTURE_FPS = 15             # images par seconde demandées à chaque caméra
STALL_SECONDS = 5.0          # plus d'image depuis 5 s = caméra figée
stop = threading.Event()     # arrêt de l'application (redémarrage)

QUALITIES = {'standard': (640, 480), 'hd': (1280, 720)}


def backend():
    """Pilote vidéo adapté au système : V4L2 sous Linux, DirectShow sous
    Windows (s'ouvre vite et accepte le format MJPG des caméras USB)."""
    if sys.platform.startswith('linux'):
        return cv2.CAP_V4L2
    if sys.platform == 'win32':
        return cv2.CAP_DSHOW
    return cv2.CAP_ANY


def resolve(value):
    """Valeur de réglage ('2', '/dev/v4l/by-id/...') -> périphérique pour OpenCV."""
    value = str(value).strip()
    if value.isdigit():
        return int(value)
    return os.path.realpath(value)


def usb_cameras_linux():
    return sorted(glob.glob('/dev/v4l/by-id/usb-*-video-index0'))


def candidates():
    """Caméras à essayer pendant l'initialisation : [{'value', 'label'}]."""
    found = []
    if sys.platform.startswith('linux'):
        paths = usb_cameras_linux()
        for path in paths:
            dev = os.path.realpath(path)
            try:
                name = open(f'/sys/class/video4linux/{os.path.basename(dev)}/name',
                            encoding='utf-8').read().strip()
            except OSError:
                name = os.path.basename(path)
            found.append({'value': path, 'label': f'{name} ({dev})'})
        if not paths:   # pas de nom USB (rare) : on essaie /dev/video0 à 9
            found = [{'value': f'/dev/video{i}', 'label': f'/dev/video{i}'}
                     for i in range(10) if os.path.exists(f'/dev/video{i}')]
    else:
        # Windows : OpenCV ne donne pas le nom des caméras, seulement leur numéro.
        found = [{'value': str(i), 'label': f'Caméra {i}' + (
            " (souvent la webcam intégrée d'un PC portable)" if i == 0 else '')}
            for i in range(6)]
    return found


def _configure(cap, size, fps=CAPTURE_FPS):
    mjpg = cv2.VideoWriter_fourcc(*'MJPG')
    # Format compressé MJPG : sans lui, deux caméras saturent le bus USB et
    # l'image se fige. Certains pilotes ne l'acceptent qu'avant la taille,
    # d'autres qu'après : on le demande deux fois.
    cap.set(cv2.CAP_PROP_FOURCC, mjpg)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, size[0])
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, size[1])
    cap.set(cv2.CAP_PROP_FOURCC, mjpg)
    cap.set(cv2.CAP_PROP_FPS, fps)             # moins d'images = moins de débit USB et de calcul
    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)


def fourcc_name(cap):
    code = int(cap.get(cv2.CAP_PROP_FOURCC) or 0)
    name = ''.join(chr((code >> (8 * i)) & 0xFF) for i in range(4)).strip('\x00 ')
    return name if name.isprintable() and name else '?'


def open_capture(device, size, fps=CAPTURE_FPS):
    with _open_lock:
        cap = cv2.VideoCapture(device, backend())
        if cap.isOpened():
            _configure(cap, size, fps)
            # Format non compressé à grande taille : on redescend en 640x480
            # pour ne pas saturer l'USB quand deux caméras tournent.
            if fourcc_name(cap) not in ('MJPG', '?') and size[0] > 640:
                _configure(cap, (640, 480), fps)
        return cap


def snapshot(value, size=(640, 480)):
    """Ouvre une caméra, prend une image et la referme. Retourne le JPEG
    (bytes) ou None si la caméra ne donne pas d'image."""
    try:
        cap = open_capture(resolve(value), size)
    except Exception:
        return None
    try:
        if not cap.isOpened():
            return None
        frame = None
        for _ in range(8):           # les premières images sont souvent noires
            ok, img = cap.read()
            if ok:
                frame = img
        if frame is None:
            return None
        ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return buf.tobytes() if ok else None
    finally:
        cap.release()


class Camera:
    """Une caméra lue en continu ; garde seulement l'image la plus récente.

    device_getter() -> périphérique OpenCV, ou None si la caméra n'est pas
    utilisée (rôle « aucune » ou partagée avec l'autre caméra)."""

    def __init__(self, name, device_getter, on_status, size_getter, idle_status='Non utilisée',
                 fps_getter=lambda: CAPTURE_FPS):
        self.name = name
        self.device_getter = device_getter
        self.size_getter = size_getter
        self.fps_getter = fps_getter
        self.idle_status = idle_status
        self._report = on_status
        self.status = 'Initialisation'
        self.reconnect = threading.Event()   # rouvrir (réglage changé)
        self.cond = threading.Condition()
        self.frame = None
        self.frame_time = 0.0
        self.thread = None
        self.info = ''
        self.connected_status = ''
        self.reading_since = None    # lecture en cours depuis... (détection d'une caméra figée)

    def on_status(self, text):
        self.status = text
        self._report(text)

    def _clear(self):
        with self.cond:
            self.frame = None

    def _wait(self, seconds):
        self.reconnect.wait(seconds)

    def run(self):
        """Boucle de la caméra. Une erreur imprévue (pilote, câble) ne doit
        jamais arrêter la caméra pour de bon : on la note et on recommence."""
        while not stop.is_set():
            try:
                self._run()
            except Exception as exc:
                self._release()              # sinon la caméra reste « occupée » et ne repart jamais
                self._clear()
                self.reading_since = None
                self.on_status(f'Erreur caméra : {exc} (nouvel essai dans 2 s)')
                try:
                    import journal
                    journal.log(f'Erreur caméra {self.name} : {exc!r}')
                except Exception:
                    pass
                self._wait(2)

    def _release(self):
        cap, self._cap = getattr(self, '_cap', None), None
        if cap is not None:
            try:
                cap.release()
            except Exception:
                pass

    def _run(self):
        while not stop.is_set():
            self.reconnect.clear()
            if paused.is_set():
                self._clear()
                self.on_status('En pause (initialisation des caméras)')
                while paused.is_set() and not stop.is_set():
                    time.sleep(0.2)
                continue
            device = self.device_getter()
            if device is None:
                self._clear()
                self.on_status(self.idle_status)
                self._wait(2)
                continue
            cap = self._cap = open_capture(device, self.size_getter(), self.fps_getter())
            if not cap.isOpened():
                self._release()
                self.on_status(f'Déconnectée : caméra {device} introuvable')
                self._wait(2)          # réessaie dans 2 s, ou tout de suite si le réglage change
                continue
            fmt = fourcc_name(cap)
            w, h = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)), int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
            self.info = f'{w}×{h} {fmt}'
            self.connected_status = f'Connectée ({device}, {self.info})'
            self.on_status(self.connected_status)
            while True:
                if self.reconnect.is_set() or stop.is_set() or paused.is_set():
                    self._clear()
                    break
                self.reading_since = time.monotonic()
                ok, frame = cap.read()
                now = time.monotonic()
                self.reading_since = None
                if not ok:
                    self.on_status('Déconnectée : plus d’image')
                    self._clear()    # l'aperçu affiche « Aucune image »
                    break
                with self.cond:
                    self.frame, self.frame_time = frame, now
                    self.cond.notify_all()
            self._release()
            if not (self.reconnect.is_set() or paused.is_set()):
                self._wait(2)
        self.on_status('Arrêtée')

    def start(self):
        self.thread = threading.Thread(target=self.run, daemon=True, name=f'camera-{self.name}')
        self.thread.start()
        return self

    def next_frame(self, after):
        """Attend une image plus récente que `after` (1 s au plus)."""
        with self.cond:
            self.cond.wait_for(lambda: self.frame_time > after, timeout=1.0)
            return self.frame, self.frame_time

    def stalled_for(self):
        """Secondes passées bloqué dans la lecture d'une image (0 si tout va bien)."""
        since = self.reading_since
        return time.monotonic() - since if since else 0.0

    def is_released(self):
        """La caméra est-elle libérée (pour l'initialisation) ?"""
        return self.frame is None and not self.status.startswith('Connectée')


def shutdown(cams, timeout=3.0):
    """Libère toutes les caméras (avant un redémarrage de l'application)."""
    stop.set()
    for cam in cams:
        if cam is not None:
            cam.reconnect.set()
    for cam in cams:
        if cam is not None and cam.thread is not None:
            cam.thread.join(timeout)
