"""Test de fumée de l'exécutable construit (lancé par GitHub Actions sur
Windows, Linux et Raspberry Pi) : démarrage, pages, enregistrement d'un
réglage, redémarrage depuis l'application.

Usage : python tests/smoke_test.py dist/VisionMarathon/VisionMarathon[.exe]
"""
import json
import os
import subprocess
import sys
import time
import urllib.request

BASE = 'http://127.0.0.1:5000'


def get(path):
    return json.load(urllib.request.urlopen(BASE + path, timeout=3))


def post(path, data=None):
    req = urllib.request.Request(BASE + path, json.dumps(data or {}).encode(),
                                 {'Content-Type': 'application/json'}, method='POST')
    return json.load(urllib.request.urlopen(req, timeout=5))


def wait(cond=lambda j: True, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        try:
            j = get('/api/status')
            if cond(j):
                return j
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit('ÉCHEC : l\'application ne répond pas')


def check(cond, label):
    print(('OK    ' if cond else 'ÉCHEC ') + label, flush=True)
    if not cond:
        raise SystemExit(1)


def main(exe):
    folder = os.path.dirname(os.path.abspath(exe))
    with open(os.path.join(folder, 'config.ini'), 'w', encoding='utf-8') as f:
        f.write('[serveur]\nouvrir_navigateur = non\n')      # pas de navigateur sur le serveur de test
    proc = subprocess.Popen([os.path.abspath(exe)], cwd=folder)
    try:
        boot = wait()['boot_id']
        check(True, 'démarrage')
        first = urllib.request.urlopen(BASE + '/', timeout=5)
        check(first.geturl().endswith('/initialisation'), 'premier lancement : page d\'initialisation')
        scan = post('/api/init/scan')            # aucune caméra sur le serveur de test : liste vide
        check(isinstance(scan['cameras'], list), f'recherche des caméras ({len(scan["cameras"])} trouvée(s))')
        check(post('/api/init/save', {'bib': 'aucune', 'media': 'aucune'})['ok'], 'initialisation enregistrée')
        for page in ['/', '/inscription', '/reglages', '/medias', '/initialisation',
                     '/export/classement.csv', '/export/passages.csv', '/api/medias']:
            check(urllib.request.urlopen(BASE + page, timeout=5).status == 200, f'page {page}')
        settings = get('/api/settings')
        check('cameras' in settings and 'serial_ports' in settings, 'listes caméras / ports')
        post('/api/settings', {**settings['settings'], 'tour_minimum': 25})
        with open(os.path.join(folder, 'config.ini'), encoding='utf-8') as f:
            check('tour_minimum = 25' in f.read(), 'réglage enregistré dans config.ini')
        post('/api/restart')
        new = wait(lambda j: j['boot_id'] != boot)
        check(new['boot_id'] != boot, 'redémarrage depuis l\'application')
        check(get('/api/settings')['settings']['tour_minimum'] == 25, 'réglage conservé après redémarrage')
        print('TEST DE FUMÉE RÉUSSI', flush=True)
    finally:
        proc.terminate()
        if sys.platform == 'win32':           # le redémarrage crée un nouveau processus
            subprocess.run(['taskkill', '/F', '/IM', os.path.basename(exe)], capture_output=True)
        else:
            # par nom exact (pas -f : le chemin figure aussi dans la ligne de commande de ce test)
            subprocess.run(['pkill', '-x', os.path.basename(exe)[:15]], capture_output=True)
        time.sleep(2)
        for name in ('config.ini', 'competition.db', 'competition.db-wal', 'competition.db-shm',
                     'journal.txt', 'journal.old.txt', 'journal.crash.txt'):
            try:
                os.remove(os.path.join(folder, name))   # ne pas livrer les fichiers du test
            except OSError:
                pass


if __name__ == '__main__':
    main(sys.argv[1])
