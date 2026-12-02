"""Journal de l'application : console + fichier journal.txt, sans jamais bloquer.

Sous Windows, cliquer dans la fenêtre noire (mode « Édition rapide ») met
en pause tout affichage dans la console : un print() bloquait alors le
comptage des tours, et toute l'application se figeait. Ici, les messages
passent par une file d'attente et un fil dédié les écrit : si la console
est bloquée, seul ce fil attend, le chronométrage continue.
"""
import faulthandler
import queue
import sys
import threading
import time
import traceback
from datetime import datetime

import config

MAX_BYTES = 2_000_000              # au-delà, journal.txt devient journal.old.txt
_queue = queue.Queue(maxsize=5000)
_started = False


def path():
    return config.DATA_DIR / 'journal.txt'


def log(message, console=True):
    """Écrit un message (ne bloque jamais ; ignoré si la file est pleine)."""
    line = f'{datetime.now().isoformat(sep=" ", timespec="seconds")} {message}'
    try:
        _queue.put_nowait((line, console))
    except queue.Full:
        pass
    if not _started:                  # avant le démarrage (autotest) : écriture directe
        _drain()


def _write_file(lines):
    try:
        p = path()
        if p.exists() and p.stat().st_size > MAX_BYTES:
            p.replace(p.with_name('journal.old.txt'))
        with open(p, 'a', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
    except OSError:
        pass


def _drain():
    lines, console_lines = [], []
    while True:
        try:
            line, console = _queue.get_nowait()
        except queue.Empty:
            break
        lines.append(line)
        if console:
            console_lines.append(line)
    if lines:
        _write_file(lines)
    return console_lines


def _console_worker():
    # Fichier d'abord, console ensuite : si la console est bloquée, le
    # fichier continue d'être écrit au prochain passage dans la boucle.
    while True:
        time.sleep(0.2)
        for line in _drain():
            try:
                print(line, flush=True)
            except Exception:
                pass


def start():
    global _started
    _started = True
    threading.Thread(target=_console_worker, daemon=True, name='journal').start()


def dump_threads(reason):
    """Écrit dans journal.txt où en est chaque fil d'exécution (pour comprendre un blocage)."""
    frames = sys._current_frames()
    names = {t.ident: t.name for t in threading.enumerate()}
    lines = [f'=== DIAGNOSTIC : {reason} ===']
    for ident, frame in frames.items():
        lines.append(f'--- fil {names.get(ident, ident)}')
        lines.extend(l.rstrip() for l in traceback.format_stack(frame)[-6:])
    log('\n'.join(lines), console=False)


def disable_windows_quick_edit():
    """Désactive le mode « Édition rapide » de la console Windows : un clic
    dans la fenêtre ne met plus l'application en pause."""
    if sys.platform != 'win32':
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)          # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_QUICK_EDIT_MODE, ENABLE_EXTENDED_FLAGS = 0x0040, 0x0080
            kernel32.SetConsoleMode(handle, (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS)
    except Exception:
        pass


def enable_crash_dump():
    """En cas de plantage grave (bibliothèque C), écrire la pile dans journal.crash.txt."""
    try:
        f = open(config.DATA_DIR / 'journal.crash.txt', 'a', encoding='utf-8')
        faulthandler.enable(file=f)
    except Exception:
        pass
