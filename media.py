"""Caméra vidéo / photos : à chaque passage compté, enregistre une photo et
un clip vidéo de quelques secondes AVANT et APRÈS la ligne.

La caméra est lue en continu et ses dernières secondes sont gardées en
mémoire (images compressées en JPEG) : même si le passage est détecté avec un
peu de retard (lecture du dossard), le clip montre le participant arriver.

Format : vidéo AVI (MJPG), lisible partout (VLC, lecteur Windows) et écrite
par OpenCV sans codec supplémentaire ; l'application la relit elle-même pour
l'afficher dans la page Vidéos.
"""
import os
import queue
import shutil
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

import cameras
import config

MODES = ('video', 'photo', 'off')
BUFFER_EXTRA = 6.0          # secondes gardées en plus du « avant » (retard de détection)
MAX_JOBS = 40               # clips en cours en même temps (gros peloton)
MIN_FREE_BYTES = 500_000_000   # sous 500 Mo libres, on n'enregistre plus (disque plein = plantages)
_disk = {'time': 0.0, 'free': None}

_state = {'status': 'Non utilisée', 'recording': 0, 'saved': 0, 'last_error': None}
_lock = threading.Lock()
_jobs = []                  # enregistrements en cours
_buffer = deque()           # (instant, jpeg)
_writer_queue = queue.Queue()
_camera = None              # caméra propre aux vidéos (None si partagée)
_source = None              # caméra dont on lit les images
reconnect = threading.Event()
_on_saved = lambda item: None   # app.py : enregistre la vidéo dans la base
_resolve = lambda epc: (None, None)   # app.py : epc -> (nom, dossard)


# ------------------------------------------------------------------ réglages

def mode():
    value = config.get('media', 'mode')
    return value if value in MODES else 'video'


def role():
    """'aucune', 'dossards' (même caméra que les dossards) ou un périphérique."""
    value = config.get('media', 'camera') or 'aucune'
    return value if value else 'aucune'


def enabled():
    return role().lower() != 'aucune' and mode() != 'off'


def before_seconds():
    return min(max(config.get_float('media', 'avant', 2.0), 0.0), 10.0)


def after_seconds():
    return min(max(config.get_float('media', 'apres', 3.0), 0.5), 20.0)


def fps():
    return min(max(config.get_int('media', 'fps', 15), 5), 30)


def size():
    return cameras.QUALITIES.get(config.get('media', 'qualite'), cameras.QUALITIES['standard'])


def folder():
    custom = config.get('media', 'dossier')
    return Path(custom) if custom else config.DATA_DIR / 'medias'


def device():
    """Périphérique de la caméra vidéo, ou None (aucune / partagée)."""
    value = role()
    if value.lower() in ('aucune', 'dossards'):
        return None
    return cameras.resolve(value)


def status():
    with _lock:
        text = _state['status']
        if role().lower() == 'dossards' and enabled():
            text = 'Utilise la caméra des dossards'
        elif role().lower() == 'aucune':
            text = 'Non utilisée'
        elif mode() == 'off':
            text = text + ' · enregistrement désactivé'
        return {'status': text, 'recording': _state['recording'], 'saved': _state['saved'],
                'error': _state['last_error'], 'mode': mode(), 'enabled': enabled()}


def _set_status(text):
    with _lock:
        _state['status'] = text


# ------------------------------------------------------------------ enregistrement

def trigger(instant, epc=None, lap=None, passage_id=None, kind='passage'):
    """Demande une photo / un clip autour de `instant` (time.monotonic()).
    Ne bloque pas : appelé depuis le comptage des tours."""
    if not enabled():
        return False
    free = free_bytes()
    if free is not None and free < MIN_FREE_BYTES:
        with _lock:
            _state['last_error'] = f'Disque presque plein ({free // 1_000_000} Mo libres) : enregistrement arrêté'
        return False
    before = before_seconds() if mode() == 'video' else 0.0
    after = after_seconds() if mode() == 'video' else 0.5
    with _lock:
        if len(_jobs) >= MAX_JOBS:
            _state['last_error'] = 'Trop de passages en même temps : clip ignoré'
            return False
        frames = [(t, jpg) for t, jpg in _buffer if t >= instant - before]
        _jobs.append({'instant': instant, 'start': instant - before, 'end': instant + after,
                      'frames': frames, 'epc': epc, 'lap': lap, 'passage_id': passage_id,
                      'kind': kind, 'mode': mode(), 'created': datetime.now()})
        _state['recording'] = len(_jobs)
    return True


def free_bytes():
    """Espace libre sur le disque des vidéos (relu toutes les 10 s)."""
    now = time.monotonic()
    if now - _disk['time'] > 10:
        target = folder()
        while not target.exists() and target != target.parent:
            target = target.parent
        try:
            _disk['free'] = shutil.disk_usage(target).free
        except OSError:
            _disk['free'] = None
        _disk['time'] = now
    return _disk['free']


def _sweep(now, force=False):
    """Termine les clips dont la fin est passée, même si la caméra n'envoie
    plus d'images (sinon ils resteraient « en cours » pour toujours)."""
    with _lock:
        finished = [job for job in _jobs if force or now > job['end'] + 1.0]
        for job in finished:
            _jobs.remove(job)
            _writer_queue.put(job)
        _state['recording'] = len(_jobs)


def _keep_frame(frame, now):
    """Compresse l'image, la garde dans la mémoire tampon et l'ajoute aux clips en cours."""
    target = size()
    if frame.shape[1] != target[0]:
        frame = cv2.resize(frame, (target[0], int(frame.shape[0] * target[0] / frame.shape[1])))
    ok, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if not ok:
        return
    jpg = buf.tobytes()
    keep = before_seconds() + BUFFER_EXTRA
    with _lock:
        _buffer.append((now, jpg))
        while _buffer and now - _buffer[0][0] > keep:
            _buffer.popleft()
        finished = []
        for job in _jobs:
            if job['start'] <= now <= job['end']:
                job['frames'].append((now, jpg))
            if now > job['end']:
                finished.append(job)
        for job in finished:
            _jobs.remove(job)
            _writer_queue.put(job)
        _state['recording'] = len(_jobs)


def _capture_worker():
    last = 0.0
    kept = 0.0
    while not cameras.stop.is_set():
        _sweep(time.monotonic())
        src = _source_camera()
        if src is None or not enabled():
            _sweep(0, force=True)            # caméra retirée : on écrit ce qui a été filmé
            with _lock:
                _buffer.clear()
            time.sleep(0.5)
            continue
        frame, frame_time = src.next_frame(last)
        if frame is None or frame_time <= last:
            continue
        last = frame_time
        if frame_time - kept < 1.0 / fps() - 0.005:     # cadence choisie (ex. 15 images/s)
            continue
        kept = frame_time
        _keep_frame(frame, frame_time)


def _source_camera():
    if role().lower() == 'dossards':
        import vision
        return vision._camera
    return _camera


def _safe(text):
    return ''.join(c if c.isalnum() or c in '-_' else '-' for c in str(text))[:40]


def write_job(job):
    """Écrit la photo (image la plus proche du passage) et la vidéo AVI."""
    frames = sorted(job['frames'])
    if not frames:
        with _lock:
            _state['last_error'] = 'Aucune image pour ce passage (caméra vidéo déconnectée ?)'
        return None
    name, bib = _resolve(job['epc']) if job['epc'] else (None, None)
    day = job['created'].strftime('%Y-%m-%d')
    base = job['created'].strftime('%H%M%S')
    if bib:
        base += f'_dossard-{_safe(bib)}'
    elif job['kind'] == 'manuel':
        base += '_manuel'
    if job['lap']:
        base += f'_tour-{job["lap"]}'
    out_dir = folder() / day
    out_dir.mkdir(parents=True, exist_ok=True)
    stem, n = base, 1
    while (out_dir / f'{stem}.jpg').exists():
        n += 1
        stem = f'{base}_{n}'
    photo_t, photo_jpg = min(frames, key=lambda f: abs(f[0] - job['instant']))
    photo_path = out_dir / f'{stem}.jpg'
    photo_path.write_bytes(photo_jpg)
    video_path = None
    duration = 0.0
    if job['mode'] == 'video' and len(frames) >= 2:
        duration = frames[-1][0] - frames[0][0]
        rate = max(1.0, (len(frames) - 1) / duration) if duration > 0 else fps()
        first = cv2.imdecode(np.frombuffer(frames[0][1], np.uint8), cv2.IMREAD_COLOR)
        h, w = first.shape[:2]
        video_path = out_dir / f'{stem}.avi'
        writer = cv2.VideoWriter(str(video_path), cv2.VideoWriter_fourcc(*'MJPG'), rate, (w, h))
        for _, jpg in frames:
            img = cv2.imdecode(np.frombuffer(jpg, np.uint8), cv2.IMREAD_COLOR)
            if img.shape[:2] != (h, w):
                img = cv2.resize(img, (w, h))
            writer.write(img)
        writer.release()
    item = {'epc': job['epc'], 'name': name, 'bib': bib, 'lap': job['lap'],
            'passage_id': job['passage_id'], 'kind': job['kind'],
            'photo': str(photo_path), 'video': str(video_path) if video_path else None,
            'duration': round(duration, 2), 'created': job['created'].isoformat(timespec='seconds')}
    with _lock:
        _state['saved'] += 1
        _state['last_error'] = None
    _on_saved(item)
    return item


def _writer_worker():
    while True:
        job = _writer_queue.get()
        try:
            write_job(job)
        except Exception as exc:          # disque plein, dossier inaccessible...
            with _lock:
                _state['last_error'] = f'Erreur d\'enregistrement : {exc}'


# ------------------------------------------------------------------ lecture dans l'appli

def play_frames(path):
    """Images JPEG d'une vidéo AVI (MJPG) enregistrée par l'application, et sa cadence."""
    cap = cv2.VideoCapture(str(path), cv2.CAP_OPENCV_MJPEG)
    if not cap.isOpened():
        cap = cv2.VideoCapture(str(path))
    rate = cap.get(cv2.CAP_PROP_FPS) or fps()
    try:
        while True:
            ok, img = cap.read()
            if not ok:
                break
            ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 80])
            if ok:
                yield buf.tobytes(), rate
    finally:
        cap.release()


def disk_usage():
    total, count = 0, 0
    root = folder()
    if root.exists():
        for p in root.rglob('*'):
            if p.is_file():
                total += p.stat().st_size
                count += 1
    return total, count


def selftest():
    """Vérifie l'écriture et la relecture d'une vidéo AVI (MJPG) sur ce système."""
    import tempfile
    path = Path(tempfile.mkdtemp()) / 'test.avi'
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*'MJPG'), 15, (320, 240))
    for i in range(10):
        writer.write(np.full((240, 320, 3), i * 20, np.uint8))
    writer.release()
    n = sum(1 for _ in play_frames(path))
    print(f'Vidéo AVI : écrite {path.stat().st_size if path.exists() else 0} octets, relue {n}/10 images')
    return n == 10


def start(on_status=lambda s: None, on_saved=None, resolve=None):
    """Lance la caméra vidéo (si elle a sa propre caméra) et l'enregistreur."""
    global _camera, _on_saved, _resolve
    if on_saved:
        _on_saved = on_saved
    if resolve:
        _resolve = resolve

    def report(text):
        _set_status(text)
        on_status(text)

    _camera = cameras.Camera('video', device, report, size,
                             idle_status='Non utilisée', fps_getter=lambda: max(fps(), 15))
    _camera.reconnect = reconnect
    _camera.start()
    threading.Thread(target=capture_worker, daemon=True, name='media-capture').start()
    threading.Thread(target=writer_worker, daemon=True, name='media-writer').start()
    return _camera


def capture_worker():
    """Caméra vidéo : relancé automatiquement après une erreur imprévue."""
    import journal
    while True:
        try:
            _capture_worker()
            return
        except Exception as exc:
            journal.log(f'Erreur (Caméra vidéo) : {exc!r}, redémarrage dans 2 s')
            time.sleep(2)


def writer_worker():
    """Écriture des vidéos : relancé automatiquement après une erreur imprévue."""
    import journal
    while True:
        try:
            _writer_worker()
            return
        except Exception as exc:
            journal.log(f'Erreur (Écriture des vidéos) : {exc!r}, redémarrage dans 2 s')
            time.sleep(2)
