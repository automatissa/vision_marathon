import time
import threading
import sqlite3
import secrets
import os
import sys
import webbrowser
from collections import deque
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import serial
from serial.tools import list_ports
from flask import Flask, Response, jsonify, render_template, render_template_string, request

import cameras
import config
import journal
import media
import vision
from vision import normalize_bib

# Puces USB-série courantes des lecteurs RFID (VID, PID) : CH340, CH9102,
# CP2102, FTDI FT232R / FT231X, PL2303.
USB_SERIAL_IDS = {(0x1A86, 0x7523), (0x1A86, 0x55D4), (0x10C4, 0xEA60),
                  (0x0403, 0x6001), (0x0403, 0x6015), (0x067B, 0x2303)}
BAUDRATE = 115200
COMMAND = bytes.fromhex('AA 00 22 00 00 22 DD')
POLL_SECONDS = 0.10  # Interrogation toutes les 100 ms (au lieu de 250 ms)
MERGE_SECONDS = 5.0  # RFID et caméra à moins de 5 s d'écart = même passage
DB_PATH = config.DB_PATH
# Adresse réellement utilisée par le serveur (pour savoir si un redémarrage est nécessaire).
RUNNING_SERVER = {'host': None, 'port': None}
reader_reconnect = threading.Event()   # rouvrir le lecteur RFID (changement de port)
BOOT_ID = secrets.token_hex(4)         # change à chaque lancement (la page Réglages détecte le redémarrage)


# Réglages de course : relus à chaque passage, donc modifiables pendant la course.
def min_lap_seconds():
    """Durée minimale entre deux tours d'un même participant."""
    return max(config.get_float('course', 'tour_minimum', 10.0), 0.0)


def absence_seconds():
    """Absence nécessaire avant un nouveau passage."""
    return max(config.get_float('course', 'absence', 2.0), 0.0)


def ignore_start_seconds():
    """Détections ignorées juste après le départ (participants sur la ligne)."""
    return max(config.get_float('course', 'ignorer_depart', 0.0), 0.0)

app = Flask(__name__, template_folder=str(config.RESOURCE_DIR / 'templates'))
lock = threading.RLock()
# last_seen et armed sont indexés par (source, epc) : chaque système (RFID,
# caméra) a sa propre détection d'absence. last_lap et laps sont communs :
# un passage vu par les deux systèmes ne compte qu'une fois.
state = {'running': False, 'started_wall': None, 'started_mono': None,
         'stopped_elapsed': 0.0, 'last_seen': {}, 'armed': {}, 'last_lap': {},
         'laps': {}, 'reader': 'Initialisation', 'unknown': {},
         'scan': None, 'known_epcs': set(),
         'bib_to_epc': {}, 'last_passage': {}, 'camera': 'Initialisation',
         'camera_recent': deque(maxlen=10)}

_schema_ready = False


def connect_db():
    global _schema_ready
    if not os.path.exists(DB_PATH):       # base supprimée pendant que l'appli tourne : on la recrée
        _schema_ready = False
    db = sqlite3.connect(DB_PATH)
    if _schema_ready:
        return db
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('CREATE TABLE IF NOT EXISTS participants (epc TEXT PRIMARY KEY, name TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS passages (
        id INTEGER PRIMARY KEY AUTOINCREMENT, epc TEXT NOT NULL,
        lap INTEGER NOT NULL, lap_seconds REAL NOT NULL,
        elapsed_seconds REAL NOT NULL, timestamp TEXT NOT NULL)''')
    # Ajouts pour la caméra (sans casser une base existante).
    if 'bib' not in {r[1] for r in db.execute('PRAGMA table_info(participants)')}:
        db.execute('ALTER TABLE participants ADD COLUMN bib TEXT')
    db.execute('CREATE UNIQUE INDEX IF NOT EXISTS idx_participants_bib ON participants(bib)')
    if 'source' not in {r[1] for r in db.execute('PRAGMA table_info(passages)')}:
        db.execute("ALTER TABLE passages ADD COLUMN source TEXT NOT NULL DEFAULT 'rfid'")
    db.execute('''CREATE TABLE IF NOT EXISTS medias (
        id INTEGER PRIMARY KEY AUTOINCREMENT, epc TEXT, name TEXT, bib TEXT, lap INTEGER,
        passage_id INTEGER, kind TEXT NOT NULL, photo TEXT, video TEXT,
        duration REAL, created TEXT NOT NULL)''')
    db.commit()
    _schema_ready = True
    return db


def decode_frames(buf):
    frames = []
    while True:
        start = buf.find(b'\xAA')
        if start < 0:
            buf.clear()
            return frames
        del buf[:start]
        if len(buf) < 7:
            return frames
        n = int.from_bytes(buf[3:5], 'big')
        if n > 512:
            del buf[0]
            continue
        size = n + 7
        if len(buf) < size:
            return frames
        frame = bytes(buf[:size])
        if frame[-1] != 0xDD or (sum(frame[1:-2]) & 0xFF) != frame[-2]:
            del buf[0]
            continue
        del buf[:size]
        frames.append(frame)


def epc_from_frame(frame):
    if frame[1] != 0x02 or frame[2] != 0x22:
        return None
    payload = frame[5:-2]
    if len(payload) < 5:
        return None
    pc = int.from_bytes(payload[1:3], 'big')
    length = ((pc >> 11) & 0x1F) * 2
    if length < 2 or len(payload) < 3 + length:
        return None
    return payload[3:3+length].hex().upper()


def process_epc(epc, now):
    # Tous les badges sont traités indépendamment : un nouveau badge
    # peut être compté dès son premier passage, même juste après un autre.
    with lock:
        scan = state['scan']
        if scan is not None and not state['running']:
            if now <= scan['deadline']:
                scan['epcs'].add(epc)
                if 'first_seen' not in scan:
                    scan['first_seen'] = now
            return
        if not state['running']:
            return

        # Chargés une seule fois au départ : évite une requête SQLite
        # à chaque lecture d'un badge (plusieurs lectures par seconde).
        if epc not in state['known_epcs']:
            # pop puis remise : le badge passe en fin de liste (les plus récents à la fin)
            state['unknown'].pop(epc, None)
            state['unknown'][epc] = datetime.now().isoformat(timespec='seconds')
            return

        record_detection(epc, 'rfid', now)


def process_bib(bib, now):
    """Appelé par vision.py pour chaque dossard lu par la caméra."""
    with lock:
        epc = state['bib_to_epc'].get(bib)
        if not state['running']:
            # Course arrêtée : on reconnaît quand même les dossards inscrits,
            # pour pouvoir tester la caméra avant le départ.
            epc = epc or bib_owner(bib)
        recent = state['camera_recent']
        if not recent or recent[-1]['bib'] != bib:   # pas de doublons à la suite
            recent.append({'bib': bib, 'known': epc is not None,
                           'time': datetime.now().isoformat(timespec='seconds')})
        if epc is None or not state['running']:
            return
        record_detection(epc, 'camera', now)


_registered_cache = {'time': 0.0, 'bibs': set()}


def is_registered(bib):
    """Le dossard est-il inscrit ? (pour colorer l'aperçu ; relu toutes les 2 s)"""
    now = time.monotonic()
    if now - _registered_cache['time'] > 2:
        db = connect_db()
        try:
            _registered_cache['bibs'] = {r[0] for r in db.execute(
                'SELECT bib FROM participants WHERE bib IS NOT NULL')}
        finally:
            db.close()
        _registered_cache['time'] = now
    return bib in _registered_cache['bibs']


def bib_owner(bib):
    db = connect_db()
    try:
        row = db.execute('SELECT epc FROM participants WHERE bib=?', (bib,)).fetchone()
    finally:
        db.close()
    return row[0] if row else None


def set_camera_status(text):
    with lock:
        state['camera'] = text


def record_detection(epc, source, now):
    """Compte un tour pour un participant, que la détection vienne du RFID
    ('rfid') ou de la caméra ('camera'). Les mêmes règles s'appliquent aux
    deux, et un passage vu par les deux systèmes n'est compté qu'une fois."""
    with lock:
        if not state['running'] or now < state['started_mono']:
            return
        key = (source, epc)
        previous_seen = state['last_seen'].get(key)
        if previous_seen is not None and now - previous_seen >= absence_seconds():
            state['armed'][key] = True
        state['last_seen'][key] = now
        if not state['armed'].get(key, True):
            return
        if now - state['started_mono'] < ignore_start_seconds():
            # Départ sur la ligne : ce passage ne compte pas. Le participant
            # devra quitter l'antenne / la caméra puis revenir.
            state['armed'][key] = False
            return

        last_lap = state['last_lap'].get(epc)
        if last_lap is None:
            # Premier passage accepté immédiatement.
            lap_seconds = now - state['started_mono']
        else:
            # Délai minimum uniquement pour CE participant, pas les autres.
            lap_seconds = now - last_lap
            if lap_seconds < min_lap_seconds():
                mark_seen_by_both(epc, source, now)
                return

        elapsed = now - state['started_mono']
        lap = state['laps'].get(epc, 0) + 1
        db = connect_db()
        try:
            cur = db.execute(
                'INSERT INTO passages (epc, lap, lap_seconds, elapsed_seconds, timestamp, source) VALUES (?,?,?,?,?,?)',
                (epc, lap, lap_seconds, elapsed,
                 datetime.now().isoformat(timespec='seconds'), source)
            )
            db.commit()
        finally:
            db.close()
        state['laps'][epc] = lap
        state['last_lap'][epc] = now
        state['last_passage'][epc] = {'id': cur.lastrowid, 'source': source}
        media.trigger(now, epc=epc, lap=lap, passage_id=cur.lastrowid)   # photo / clip du passage
        state['armed'][key] = False
        journal.log(f'TOUR {lap}: {epc} ({source}) - {lap_seconds:.2f} s')   # ne bloque jamais (voir journal.py)


def mark_seen_by_both(epc, source, now):
    """Le passage déjà compté par un système est confirmé par l'autre."""
    passage = state['last_passage'].get(epc)
    if (passage is None or passage['source'] in (source, 'both')
            or abs(now - state['last_lap'][epc]) > MERGE_SECONDS):
        return
    db = connect_db()
    try:
        db.execute("UPDATE passages SET source='both' WHERE id=?", (passage['id'],))
        db.commit()
    finally:
        db.close()
    passage['source'] = 'both'


def update_badge_absence():
    now = time.monotonic()
    with lock:
        if not state['running']:
            return
        absence = absence_seconds()
        for key, last_seen in list(state['last_seen'].items()):
            if now - last_seen >= absence:
                state['armed'][key] = True


def find_serial_port():
    """Port du lecteur RFID : COM3, COM4... sous Windows, /dev/ttyUSB0 ou
    /dev/ttyACM0 sous Linux. Retourne None si aucun lecteur USB n'est branché."""
    setting = config.get('rfid', 'port_serie') or 'auto'
    if setting.lower() != 'auto':
        return setting
    ports = list(list_ports.comports())
    known = sorted(p.device for p in ports if (p.vid, p.pid) in USB_SERIAL_IDS)
    if known:
        return known[0]
    # Sinon, n'importe quel port série USB (les ports Bluetooth et le port
    # série interne du Raspberry Pi n'ont pas d'identifiant USB : ignorés).
    usb = sorted(p.device for p in ports if p.vid is not None)
    return usb[0] if usb else None


def _reader_worker():
    while True:
        reader_reconnect.clear()
        port = find_serial_port()
        if port is None:
            with lock:
                state['reader'] = 'Non trouvé : branche le lecteur RFID en USB'
            reader_reconnect.wait(2)     # réessaie dans 2 s, ou tout de suite si le réglage change
            continue
        try:
            with serial.Serial(port, BAUDRATE, timeout=0.02) as reader:
                with lock:
                    state['reader'] = f'Connecté ({port})'
                buf = bytearray()
                while not reader_reconnect.is_set():     # autre port choisi : on rouvre
                    update_badge_absence()
                    reader.write(COMMAND)
                    reader.flush()
                    until = time.monotonic() + POLL_SECONDS
                    while time.monotonic() < until:
                        chunk = reader.read(reader.in_waiting or 1)
                        if chunk:
                            buf.extend(chunk)
                            for frame in decode_frames(buf):
                                epc = epc_from_frame(frame)
                                if epc:
                                    process_epc(epc, time.monotonic())
        except (serial.SerialException, OSError) as exc:
            with lock:
                state['reader'] = f'Déconnecté ({port}) : {exc}'
            reader_reconnect.wait(2)


REGISTRATION_HTML = r"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Inscription RFID</title>
<style>
:root{font-family:system-ui,-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:#172337;background:#f4f6fc}
*{box-sizing:border-box}
body{margin:0;padding:24px}
main{max-width:1080px;margin:0 auto}
a{color:#185abc}
h1{margin:18px 0 22px}
.panel{background:#fff;border-radius:14px;padding:24px;margin:18px 0;box-shadow:0 3px 14px #17233712}
.panel h2{margin-top:0}
.muted{color:#607085}
button{background:#185abc;color:#fff;border:0;border-radius:8px;padding:11px 17px;cursor:pointer;font:inherit}
button:disabled{opacity:.46;cursor:not-allowed}
button.delete{background:#b42318}
button + button{margin-left:9px}
input[type=text]{padding:11px;border:1px solid #cbd5e1;border-radius:8px;max-width:100%;width:380px;font:inherit}
label[for=name],label[for=bib]{display:block;margin:16px 0 7px;font-weight:600}
.bib-cell{font-weight:650;font-variant-numeric:tabular-nums}
#message{white-space:pre-wrap;margin-top:12px}
#message.error{color:#b42318}
#message.success{color:#087443}
#badge-info{font-size:.93rem;overflow-wrap:anywhere}
.table-wrapper{width:100%;overflow-x:auto}
table{width:100%;border-collapse:collapse;margin:14px 0;min-width:630px}
th,td{text-align:left;padding:14px 12px;border-bottom:1px solid #e4eaf1}
th{background:#edf3ff;font-size:.92rem}
tr:nth-child(even) td{background:#fafbfd}
tbody tr{cursor:pointer}
tbody tr:hover td{background:#eff5ff}
tbody tr.selected td{background:#dceaff}
.name-cell{font-weight:650}
.epc-cell{font-family:ui-monospace,Consolas,monospace;font-size:.86rem;overflow-wrap:anywhere}
.pick-cell{width:60px;text-align:center}
.pick-cell input{width:18px;height:18px;accent-color:#185abc;cursor:pointer}
.actions{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:14px}
.actions button + button{margin-left:0}
#selected-label{font-size:.9rem;margin-top:12px}
@media(max-width:640px){body{padding:12px}.panel{padding:16px}h1{font-size:1.55rem}}
</style>
</head>
<body>
<main>
<a href="/">← Retour au chronométrage</a> · <a href="/reglages">⚙ Réglages</a>
<h1>Inscription des participants RFID</h1>
<section class="panel">
  <h2>Scanner un badge</h2>
  <p class="muted">Arrête la course et éloigne les autres badges de l'antenne. Clique sur « Scanner un badge », puis présente un seul badge.</p>
  <button id="scan" type="button" onclick="startScan()">Scanner un badge</button>
  <p id="message" role="status">En attente.</p>
  <p id="badge-info" class="muted"></p>
  <label for="name">Nom du participant</label>
  <input id="name" type="text" placeholder="Nom et prénom" maxlength="120" autocomplete="off">
  <label for="bib">Numéro de dossard (lu par la caméra)</label>
  <input id="bib" type="text" inputmode="numeric" pattern="[0-9]*" placeholder="Ex. 1042" maxlength="5" autocomplete="off">
  <p><button id="save" type="button" disabled onclick="save()">Enregistrer le participant</button></p>
</section>
<section class="panel">
  <h2>Participants inscrits</h2>
  <p class="muted">Sélectionne une seule ligne du tableau, puis utilise le bouton Modifier ou Supprimer ci-dessous.</p>
  <div class="table-wrapper">
    <table aria-label="Participants inscrits">
      <thead><tr><th class="pick-cell">Choix</th><th>Dossard</th><th>Nom du participant</th><th>EPC du badge</th></tr></thead>
      <tbody id="people"></tbody>
    </table>
  </div>
  <div id="selected-label" class="muted">Aucun participant sélectionné.</div>
  <div class="actions">
    <button id="edit-selected" type="button" disabled onclick="renameSelected()">Modifier</button>
    <button id="delete-selected" class="delete" type="button" disabled onclick="deleteSelected()">Supprimer</button>
  </div>
</section>
</main>
<script>
let token=null, timer=null, selectedEpc=null, participants=[], courseRunning=false;
const msg=document.getElementById('message');
const scanBtn=document.getElementById('scan');
const saveBtn=document.getElementById('save');
const tableBody=document.getElementById('people');
const editBtn=document.getElementById('edit-selected');
const deleteBtn=document.getElementById('delete-selected');
const selectedLabel=document.getElementById('selected-label');
function setMessage(text,isError=false){msg.textContent=text;msg.className=isError?'error':'success'}
async function api(path,options){
  const r=await fetch(path,options);
  const j=await r.json();
  if(!r.ok)throw Error(j.error||'Erreur');
  return j;
}
function selectedParticipant(){return participants.find(p=>p.epc===selectedEpc)||null}
function updateSelection(){
  const p=selectedParticipant();
  editBtn.disabled=!p||courseRunning;
  deleteBtn.disabled=!p||courseRunning;
  selectedLabel.textContent=p?'Participant sélectionné : '+p.name+(courseRunning?' — arrête la course pour modifier.':''):
                              'Aucun participant sélectionné.';
  for(const row of tableBody.querySelectorAll('tr[data-epc]')){
    const active=row.dataset.epc===selectedEpc;
    row.classList.toggle('selected',active);
    const radio=row.querySelector('input[type=radio]');
    if(radio)radio.checked=active;
  }
}
function selectParticipant(epc){selectedEpc=epc;updateSelection()}
async function refresh(){
  try{
    const j=await api('/api/status');
    participants=j.participants;
    courseRunning=j.running;
    if(!selectedParticipant())selectedEpc=null;
    tableBody.replaceChildren();
    if(!participants.length){
      const tr=document.createElement('tr'),td=document.createElement('td');
      td.colSpan=4;
      td.textContent='Aucun participant inscrit.';
      tr.append(td);tableBody.append(tr);
    }
    participants.forEach(p=>{
      const tr=document.createElement('tr');
      tr.dataset.epc=p.epc;
      tr.tabIndex=0;
      tr.addEventListener('click',()=>selectParticipant(p.epc));
      tr.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();selectParticipant(p.epc)}});
      const choose=document.createElement('td');choose.className='pick-cell';
      const radio=document.createElement('input');radio.type='radio';radio.name='participant';
      radio.setAttribute('aria-label','Sélectionner '+p.name);
      radio.checked=p.epc===selectedEpc;
      choose.append(radio);
      const bib=document.createElement('td');bib.className='bib-cell';bib.textContent=p.bib||'—';
      const name=document.createElement('td');name.className='name-cell';name.textContent=p.name;
      const epc=document.createElement('td');epc.className='epc-cell';epc.textContent=p.epc;
      tr.append(choose,bib,name,epc);tableBody.append(tr);
    });
    updateSelection();
  }catch(e){setMessage('Impossible de charger les participants : '+e.message,true)}
}
async function renameSelected(){
  const p=selectedParticipant();
  if(!p)return;
  const name=prompt('Nouveau nom du participant :',p.name);
  if(name===null)return;
  const cleaned=name.trim();
  if(!cleaned||cleaned.length>120){alert('Nom invalide.');return}
  const bib=prompt('Numéro de dossard (vide = aucun) :',p.bib||'');
  if(bib===null)return;
  try{
    await api('/api/participants/rename',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({epc:p.epc,name:cleaned,bib:bib.trim()})
    });
    setMessage('Participant modifié avec succès.');
    await refresh();
  }catch(e){alert(e.message)}
}
async function deleteSelected(){
  const p=selectedParticipant();
  if(!p||!confirm('Supprimer le participant '+p.name+' ?'))return;
  try{
    await api('/api/participants/delete',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({epc:p.epc})
    });
    selectedEpc=null;
    setMessage('Participant supprimé.');
    await refresh();
  }catch(e){alert(e.message)}
}
async function startScan(){
  clearInterval(timer);timer=null;token=null;
  saveBtn.disabled=true;
  document.getElementById('badge-info').textContent='';
  scanBtn.disabled=true;
  try{
    const j=await api('/api/scan/start',{method:'POST'});
    token=j.token;
    setMessage('Recherche en cours (15 secondes)…');
    timer=setInterval(poll,500);
  }catch(e){setMessage(e.message,true);scanBtn.disabled=false}
}
async function poll(){
  if(!token)return;
  try{
    const j=await api('/api/scan/status?token='+encodeURIComponent(token));
    if(j.status==='waiting')return;
    clearInterval(timer);timer=null;scanBtn.disabled=false;
    if(j.status==='ready'){
      document.getElementById('badge-info').textContent='Badge : '+j.epc;
      setMessage('Badge détecté ! Saisis son nom puis enregistre.');
      saveBtn.disabled=false;
    }else{
      token=null;
      setMessage(j.status==='multiple'?'Plusieurs badges détectés. Éloigne les autres badges puis recommence.':'Aucun badge détecté. Réessaie.',true);
    }
  }catch(e){clearInterval(timer);timer=null;scanBtn.disabled=false;setMessage(e.message,true)}
}
async function save(){
  const name=document.getElementById('name').value.trim();
  const bib=document.getElementById('bib').value.trim();
  if(!name){setMessage('Saisis un nom.',true);return}
  if(!token){setMessage('Scanne d’abord un badge.',true);return}
  saveBtn.disabled=true;
  try{
    await api('/api/scan/confirm',{
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({token,name,bib})
    });
    setMessage('Participant enregistré !');
    document.getElementById('badge-info').textContent='';
    document.getElementById('name').value='';
    document.getElementById('bib').value='';
    token=null;
    await refresh();
  }catch(e){setMessage(e.message,true);saveBtn.disabled=false}
}
refresh();
</script>
</body></html>"""

@app.get('/inscription')
def registration_page():
    return render_template_string(REGISTRATION_HTML)

@app.post('/api/scan/start')
def scan_start():
    with lock:
        if state['running']:
            return jsonify(error='Arrête la course avant les inscriptions.'), 409
        token = secrets.token_urlsafe(24)
        state['scan'] = {'token': token, 'deadline': time.monotonic()+15,
                         'epcs': set(), 'finished': False}
        return jsonify(token=token)

@app.get('/api/scan/status')
def scan_status():
    with lock:
        scan = state['scan']
        if scan is None or request.args.get('token') != scan['token']:
            return jsonify(error='Scan expiré ou remplacé.'), 404
        if state['running']:
            return jsonify(error='Course en cours.'), 409
        # Répondre rapidement après la première lecture.
        now = time.monotonic()
        first = scan.get('first_seen')
        if first is None and now < scan['deadline']:
            return jsonify(status='waiting')
        if first is not None and now < min(first + 0.8, scan['deadline']):
            return jsonify(status='waiting')
        if len(scan['epcs']) == 0:
            return jsonify(status='empty')
        if len(scan['epcs']) > 1:
            return jsonify(status='multiple')
        return jsonify(status='ready', epc=next(iter(scan['epcs'])))

def parse_bib(data):
    """Retourne (dossard ou None, erreur ou None). Un champ vide = pas de dossard."""
    raw = str(data.get('bib') or '').strip()
    if not raw:
        return None, None
    bib = normalize_bib(raw)
    if bib is None:
        return None, 'Numéro de dossard invalide (chiffres uniquement, 5 au maximum).'
    return bib, None


BIB_TAKEN = 'Ce numéro de dossard est déjà utilisé.'


@app.post('/api/scan/confirm')
def scan_confirm():
    data = request.get_json(silent=True) or {}
    name = str(data.get('name', '')).strip()
    bib, bib_error = parse_bib(data)
    if bib_error:
        return jsonify(error=bib_error), 400
    with lock:
        scan = state['scan']
        if state['running']:
            return jsonify(error='Course en cours.'), 409
        if (not scan or scan['token'] != data.get('token') or
                ('first_seen' not in scan or
                 time.monotonic() < min(scan['first_seen'] + 0.8,
                                        scan['deadline'])) or
                len(scan['epcs']) != 1):
            return jsonify(error='Scan invalide : recommence.'), 409
        if not name or len(name) > 120:
            return jsonify(error='Nom invalide.'), 400
        epc = next(iter(scan['epcs']))
        db = connect_db()
        try:
            if db.execute('SELECT 1 FROM participants WHERE epc=?', (epc,)).fetchone():
                return jsonify(error='Ce badge est déjà inscrit.'), 409
            db.execute('INSERT INTO participants(epc,name,bib) VALUES (?,?,?)', (epc, name, bib))
            db.commit()
        except sqlite3.IntegrityError:
            return jsonify(error=BIB_TAKEN), 409
        finally:
            db.close()
        state['scan'] = None
    return jsonify(ok=True, epc=epc)

@app.get('/')
def home():
    # Premier lancement : d'abord dire quelle caméra fait quoi.
    if not config.get_bool('general', 'initialise') and request.args.get('passer') is None:
        from flask import redirect
        return redirect('/initialisation')
    return render_template('index.html')


# ---------------------------------------------------------------- Vidéos / photos

def resolve_epc(epc):
    """epc -> (nom, dossard), pour nommer les vidéos."""
    db = connect_db()
    try:
        row = db.execute('SELECT name, bib FROM participants WHERE epc=?', (epc,)).fetchone()
    finally:
        db.close()
    return (row[0], row[1]) if row else (None, None)


def save_media(item):
    """Appelé par media.py quand une photo / vidéo est écrite sur le disque."""
    db = connect_db()
    try:
        db.execute('INSERT INTO medias (epc, name, bib, lap, passage_id, kind, photo, video, duration, created) '
                   'VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (item['epc'], item['name'], item['bib'], item['lap'], item['passage_id'],
                    item['kind'], item['photo'], item['video'], item['duration'], item['created']))
        db.commit()
    finally:
        db.close()


def media_row(media_id):
    db = connect_db()
    try:
        return db.execute('SELECT id, photo, video FROM medias WHERE id=?', (media_id,)).fetchone()
    finally:
        db.close()


@app.get('/medias')
def medias_page():
    return render_template('medias.html')


@app.get('/api/medias')
def list_medias():
    query = (request.args.get('q') or '').strip()
    db = connect_db()
    try:
        sql = 'SELECT id, epc, name, bib, lap, kind, photo, video, duration, created FROM medias'
        args = ()
        if query:
            sql += ' WHERE bib = ? OR name LIKE ? OR epc = ?'
            args = (normalize_bib(query) or query, f'%{query}%', query.upper())
        rows = db.execute(sql + ' ORDER BY id DESC LIMIT 300', args).fetchall()
    finally:
        db.close()
    used, files = media.disk_usage()
    items = [{'id': r[0], 'epc': r[1], 'name': r[2], 'bib': r[3], 'lap': r[4], 'kind': r[5],
              'has_photo': bool(r[6]) and os.path.exists(r[6]),
              'has_video': bool(r[7]) and os.path.exists(r[7]),
              'duration': r[8], 'created': r[9]} for r in rows]
    return jsonify(items=items, status=media.status(), disk_bytes=used, files=files,
                   folder=str(media.folder()))


@app.get('/medias/<int:media_id>/photo.jpg')
def media_photo(media_id):
    row = media_row(media_id)
    if not row or not row[1] or not os.path.exists(row[1]):
        return jsonify(error='Photo introuvable.'), 404
    from flask import send_file
    resp = send_file(row[1], mimetype='image/jpeg', max_age=86400)   # photo jamais modifiée : gardée en cache
    return resp


@app.get('/medias/<int:media_id>/video.avi')
def media_video(media_id):
    row = media_row(media_id)
    if not row or not row[2] or not os.path.exists(row[2]):
        return jsonify(error='Vidéo introuvable.'), 404
    from flask import send_file
    return send_file(row[2], mimetype='video/x-msvideo', as_attachment=True,
                     download_name=os.path.basename(row[2]))


@app.get('/medias/<int:media_id>/lecture.mjpg')
def media_play(media_id):
    """Lecture de la vidéo dans la page (les navigateurs ne lisent pas l'AVI)."""
    row = media_row(media_id)
    if not row or not row[2] or not os.path.exists(row[2]):
        return jsonify(error='Vidéo introuvable.'), 404

    def frames():
        for jpg, rate in media.play_frames(row[2]):
            yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + jpg + b'\r\n'
            time.sleep(1 / max(rate, 1))
    return Response(frames(), mimetype='multipart/x-mixed-replace; boundary=frame',
                    headers={'Cache-Control': 'no-store'})


@app.post('/api/medias/<int:media_id>/delete')
def delete_media(media_id):
    row = media_row(media_id)
    if not row:
        return jsonify(error='Introuvable.'), 404
    for path in row[1:]:
        if path and os.path.exists(path):
            os.remove(path)
    db = connect_db()
    try:
        db.execute('DELETE FROM medias WHERE id=?', (media_id,))
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True)


@app.post('/api/medias/delete-all')
def delete_all_medias():
    db = connect_db()
    try:
        rows = db.execute('SELECT photo, video FROM medias').fetchall()
        for row in rows:
            for path in row:
                if path and os.path.exists(path):
                    os.remove(path)
        db.execute('DELETE FROM medias')
        db.commit()
    finally:
        db.close()
    return jsonify(ok=True, deleted=len(rows))


@app.post('/api/medias/trigger')
def manual_media():
    """Bouton « Enregistrer maintenant » : photo / clip sans passage."""
    if not media.enabled():
        return jsonify(error="Aucune caméra vidéo active : choisis-la dans l'initialisation."), 409
    if not media.trigger(time.monotonic(), kind='manuel'):
        return jsonify(error='Enregistrement impossible pour le moment.'), 409
    return jsonify(ok=True, seconds=media.after_seconds() if media.mode() == 'video' else 0.5)


def _no_image_jpeg():
    img = np.full((360, 640, 3), 45, np.uint8)
    cv2.putText(img, 'Aucune image', (200, 190), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (200, 200, 200), 2)
    return cv2.imencode('.jpg', img)[1].tobytes()


def _jpeg_response(data):
    return Response(data, mimetype='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.get('/camera.jpg')
def camera_snapshot():
    """Image actuelle de la caméra des dossards (avec les dossards lus).
    La page la redemande quelques fois par seconde : contrairement à un flux
    continu, aucune connexion ne reste ouverte (les navigateurs n'en
    autorisent que 6 par site : au-delà, toute la page se figeait)."""
    return _jpeg_response(vision.preview_jpeg())


@app.get('/media/apercu.jpg')
def media_snapshot():
    src = media._source_camera()
    frame = src.frame if src is not None else None
    if frame is None:
        return _jpeg_response(_no_image_jpeg())
    img = cv2.resize(frame, (640, int(frame.shape[0] * 640 / frame.shape[1])))
    return _jpeg_response(cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 70])[1].tobytes())


@app.get('/media/apercu.mjpg')
def media_preview():
    """Aperçu en direct de la caméra vidéo."""
    def frames():
        while True:
            src = media._source_camera()
            frame = src.frame if src is not None else None
            if frame is None:
                img = np.full((360, 640, 3), 45, np.uint8)
                cv2.putText(img, 'Aucune image', (200, 190), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (200, 200, 200), 2)
            else:
                img = cv2.resize(frame, (640, int(frame.shape[0] * 640 / frame.shape[1])))
            ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 70])
            yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + buf.tobytes() + b'\r\n'
            time.sleep(0.2)
    return Response(frames(), mimetype='multipart/x-mixed-replace; boundary=frame',
                    headers={'Cache-Control': 'no-store'})


# ---------------------------------------------------------------- Initialisation des caméras

_init = {'snapshots': {}, 'since': None}


@app.get('/initialisation')
def init_page():
    return render_template('initialisation.html')


def _resume_cameras():
    _init['since'] = None
    cameras.paused.clear()
    vision.reconnect.set()
    media.reconnect.set()


def _init_watchdog():
    """Si la page d'initialisation est fermée sans valider, les caméras
    reprennent toutes seules au bout de 5 minutes."""
    while True:
        time.sleep(10)
        since = _init['since']
        if since is not None and time.monotonic() - since > 300:
            _resume_cameras()


@app.post('/api/init/scan')
def init_scan():
    """Libère les caméras, puis prend une photo de chaque caméra branchée."""
    with lock:
        if state['running']:
            return jsonify(error="Arrête la course avant l'initialisation."), 409
    _init['since'] = time.monotonic()
    cameras.paused.set()
    end = time.monotonic() + 5
    while time.monotonic() < end and not all(
            c is None or c.is_released() for c in (vision._camera, media._camera)):
        time.sleep(0.1)
    found = []
    _init['snapshots'] = {}
    for i, cam in enumerate(cameras.candidates()):
        jpg = cameras.snapshot(cam['value'])
        if jpg is None:
            continue
        key = str(i)
        _init['snapshots'][key] = jpg
        found.append({**cam, 'snapshot': f'/api/init/snapshot/{key}.jpg?t={time.time()}'})
    bib = config.get('camera', 'camera') or 'auto'
    if bib == 'auto':
        dev = vision.find_camera()
        bib = next((c['value'] for c in found if c['value'] == str(dev) or
                    (not str(c['value']).isdigit() and os.path.realpath(c['value']) == dev)), 'auto')
    return jsonify(cameras=found, current={'bib': bib, 'media': media.role()},
                   reader=state['reader'])


@app.get('/api/init/snapshot/<key>.jpg')
def init_snapshot(key):
    jpg = _init['snapshots'].get(key)
    if jpg is None:
        return jsonify(error='Image introuvable.'), 404
    return Response(jpg, mimetype='image/jpeg', headers={'Cache-Control': 'no-store'})


@app.post('/api/init/save')
def init_save():
    """Enregistre le rôle de chaque caméra et relance les caméras."""
    data = request.get_json(silent=True) or {}
    bib = str(data.get('bib') or 'aucune').strip()
    vid = str(data.get('media') or 'aucune').strip()
    for value in (bib, vid):
        if not (value in ('aucune', 'auto', 'dossards') or value.isdigit() or value.startswith('/dev/')):
            return jsonify(error=f'Caméra invalide : {value}'), 400
    if vid == bib and bib not in ('aucune', 'auto'):
        vid = 'dossards'                     # même caméra pour les deux rôles
    if vid == 'dossards' and bib == 'aucune':
        return jsonify(error='« Même caméra que les dossards » demande une caméra de dossards.'), 400
    config.save({('camera', 'camera'): bib, ('media', 'camera'): vid,
                 ('general', 'initialise'): 'oui'})
    _resume_cameras()
    return jsonify(ok=True)


@app.post('/api/init/resume')
def init_resume():
    """Page d'initialisation quittée sans valider : les caméras reprennent."""
    _resume_cameras()
    return jsonify(ok=True)


@app.post('/api/init/cancel')
def init_cancel():
    config.save({('general', 'initialise'): 'oui'})
    _resume_cameras()
    return jsonify(ok=True)


@app.get('/camera.mjpg')
def camera_stream():
    """Aperçu vidéo en direct (MJPEG), affiché dans la page principale."""
    def frames():
        while True:
            jpg = vision.preview_jpeg()
            yield b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + jpg + b'\r\n'
            time.sleep(1 / vision.PREVIEW_FPS)
    return Response(frames(), mimetype='multipart/x-mixed-replace; boundary=frame',
                    headers={'Cache-Control': 'no-store'})


def ranking():
    """Classement : plus de tours d'abord, puis le premier arrivé à ce nombre de tours.
    Lu sans bloquer le lecteur RFID (SQLite en mode WAL permet de lire pendant
    que le lecteur écrit)."""
    db = connect_db()
    try:
        people = db.execute('SELECT epc,name,bib FROM participants ORDER BY name').fetchall()
        passages = db.execute('SELECT epc,lap,lap_seconds,elapsed_seconds,timestamp,source '
                              'FROM passages ORDER BY id').fetchall()
    finally:
        db.close()
    by_epc = {}
    for p in passages:                    # un seul parcours des passages
        by_epc.setdefault(p[0], []).append(p)
    rows = []
    for epc, name, bib in people:
        ps = by_epc.get(epc, [])
        rows.append({'epc': epc, 'name': name, 'bib': bib, 'laps': len(ps),
                     'last_lap': ps[-1][2] if ps else None,
                     'best_lap': min((p[2] for p in ps), default=None),
                     'last_elapsed': ps[-1][3] if ps else None,
                     'last_source': ps[-1][5] if ps else None,
                     'sources': {s: sum(1 for p in ps if p[5] == s)
                                 for s in ('rfid', 'camera', 'both')}})
    rows.sort(key=lambda r: (-r['laps'], r['last_elapsed'] if r['last_elapsed'] is not None else float('inf')))
    return rows, by_epc


@app.get('/api/status')
def status():
    rows, _ = ranking()
    extra = dict(camera_rate=vision.ocr_rate(), media=media.status(), system=system_info(),
                 boot_id=BOOT_ID)
    with lock:                       # verrou tenu le moins longtemps possible
        elapsed = (time.monotonic() - state['started_mono']) if state['running'] else state['stopped_elapsed']
        data = dict(running=state['running'], elapsed=elapsed, reader=state['reader'],
                    camera=state['camera'], camera_recent=list(state['camera_recent']),
                    participants=rows, unknown=list(state['unknown'].keys())[-10:])
    return jsonify(**data, **extra)


def fmt_time(seconds):
    if seconds is None:
        return ''
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f'{int(h):02d}:{int(m):02d}:{s:05.2f}'


def csv_response(filename, header, lines):
    """CSV lisible directement par Excel en français (séparateur ;, UTF-8 avec BOM)."""
    import csv
    import io
    out = io.StringIO()
    writer = csv.writer(out, delimiter=';', lineterminator='\r\n')
    writer.writerow(header)
    writer.writerows(lines)
    return Response('﻿' + out.getvalue(), mimetype='text/csv; charset=utf-8',
                    headers={'Content-Disposition': f'attachment; filename="{filename}"'})


SOURCE_LABELS = {'rfid': 'RFID', 'camera': 'Caméra', 'both': 'Les deux'}


@app.get('/export/classement.csv')
def export_ranking():
    rows, _ = ranking()
    stamp = datetime.now().strftime('%Y-%m-%d_%Hh%M')
    return csv_response(
        f'classement_{stamp}.csv',
        ['Rang', 'Dossard', 'Nom', 'Badge EPC', 'Tours', 'Temps au dernier passage',
         'Meilleur tour', 'Dernier tour'],
        [[i, r['bib'] or '', r['name'], r['epc'], r['laps'], fmt_time(r['last_elapsed']),
          fmt_time(r['best_lap']), fmt_time(r['last_lap'])]
         for i, r in enumerate(rows, 1)])


@app.get('/export/passages.csv')
def export_passages():
    rows, by_epc = ranking()
    lines = []
    for r in rows:
        for p in by_epc.get(r['epc'], []):
            lines.append([r['bib'] or '', r['name'], r['epc'], p[1], fmt_time(p[2]),
                          fmt_time(p[3]), p[4], SOURCE_LABELS.get(p[5], p[5])])
    stamp = datetime.now().strftime('%Y-%m-%d_%Hh%M')
    return csv_response(
        f'passages_{stamp}.csv',
        ['Dossard', 'Nom', 'Badge EPC', 'Tour', 'Temps du tour', 'Temps depuis le départ',
         'Heure', 'Vu par'], lines)


# ---------------------------------------------------------------- Réglages

@app.get('/reglages')
def settings_page():
    return render_template('reglages.html')


def current_settings():
    zone = config.get_roi()
    return {
        'acces_reseau': config.get('serveur', 'hote') == '0.0.0.0',
        'port': config.get_int('serveur', 'port', 5000),
        'ouvrir_navigateur': config.get_bool('serveur', 'ouvrir_navigateur'),
        'port_serie': config.get('rfid', 'port_serie') or 'auto',
        'camera': config.get('camera', 'camera') or 'auto',
        'lectures_confirmation': config.get_int('camera', 'lectures_confirmation', 2),
        'mode_lecture': vision.read_mode(),
        'zone': list(zone) if zone else None,
        'tour_minimum': min_lap_seconds(),
        'absence': absence_seconds(),
        'ignorer_depart': ignore_start_seconds(),
        'media_camera': media.role(),
        'media_mode': media.mode(),
        'media_avant': media.before_seconds(),
        'media_apres': media.after_seconds(),
        'media_fps': media.fps(),
        'media_qualite': config.get('media', 'qualite') if config.get('media', 'qualite') in cameras.QUALITIES else 'standard',
        'media_dossier': config.get('media', 'dossier'),
    }


def restart_needed():
    host = '0.0.0.0' if config.get('serveur', 'hote') == '0.0.0.0' else '127.0.0.1'
    running_host = '0.0.0.0' if RUNNING_SERVER['host'] == '0.0.0.0' else '127.0.0.1'
    return RUNNING_SERVER['port'] is not None and (
        host != running_host or config.get_int('serveur', 'port', 5000) != RUNNING_SERVER['port'])


@app.get('/api/settings')
def get_settings():
    ports = []
    for p in sorted(list_ports.comports(), key=lambda p: p.device):
        label = p.device
        if p.description and p.description != 'n/a' and p.device not in p.description:
            label += f' – {p.description}'
        elif p.description and p.description != 'n/a':
            label = p.description
        if (p.vid, p.pid) in USB_SERIAL_IDS:
            label += ' (lecteur probable)'
        ports.append({'value': p.device, 'label': label})
    size = vision.frame_size()
    ip = local_ip()
    return jsonify(settings=current_settings(), serial_ports=ports,
                   cameras=vision.list_cameras(), frame_size=list(size) if size else None,
                   restart_needed=restart_needed(), local_ip=ip,
                   data_dir=str(config.DATA_DIR), version=config.VERSION)


# Ports au-dessus de 1024 que Chrome / Firefox refusent d'ouvrir (ERR_UNSAFE_PORT).
BROWSER_BLOCKED_PORTS = {1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000,
                         6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080}


def _number(data, key, low, high, label):
    try:
        value = float(str(data[key]).replace(',', '.'))
    except (KeyError, TypeError, ValueError):
        raise ValueError(f'{label} : nombre attendu.')
    if not low <= value <= high:
        raise ValueError(f'{label} : entre {low:g} et {high:g}.')
    return value


def _fmt_number(value):
    return f'{value:g}'


@app.post('/api/settings')
def save_settings():
    data = request.get_json(silent=True) or {}
    try:
        port = int(_number(data, 'port', 1024, 65535, 'Port de la page web'))
        if port in BROWSER_BLOCKED_PORTS:
            raise ValueError(f'Port {port} : bloqué par les navigateurs, choisis-en un autre (ex. 5000, 8080).')
        reads = int(_number(data, 'lectures_confirmation', 1, 5, 'Lectures de confirmation'))
        min_lap = _number(data, 'tour_minimum', 1, 86400, 'Temps minimum entre deux tours')
        absence = _number(data, 'absence', 0.5, 60, 'Absence avant un nouveau passage')
        ignore = _number(data, 'ignorer_depart', 0, 3600, 'Départ ignoré')
        serial_port = str(data.get('port_serie') or 'auto').strip()[:100] or 'auto'
        camera = str(data.get('camera') or 'auto').strip()[:200] or 'auto'
        if not (camera in ('auto', 'aucune') or camera.isdigit() or camera.startswith('/dev/')):
            raise ValueError('Caméra : « auto », un numéro ou un chemin /dev/...')
        media_updates = {}
        if 'media_camera' in data:          # réglages de la caméra vidéo / photos
            vid = str(data.get('media_camera') or 'aucune').strip()[:200] or 'aucune'
            if not (vid in ('aucune', 'dossards') or vid.isdigit() or vid.startswith('/dev/')):
                raise ValueError('Caméra vidéo : « aucune », « dossards », un numéro ou un chemin /dev/...')
            if vid == camera and camera not in ('auto', 'aucune'):
                vid = 'dossards'            # même caméra pour les deux rôles
            if vid == 'dossards' and camera == 'aucune':
                raise ValueError('« Même caméra que les dossards » demande une caméra de dossards.')
            vmode = str(data.get('media_mode') or 'video')
            if vmode not in media.MODES:
                raise ValueError('Mode vidéo : video, photo ou off.')
            quality = str(data.get('media_qualite') or 'standard')
            if quality not in cameras.QUALITIES:
                raise ValueError('Qualité vidéo : standard ou hd.')
            folder = str(data.get('media_dossier') or '').strip()[:300]
            if folder:
                try:
                    Path(folder).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise ValueError(f'Dossier des vidéos inaccessible : {exc}')
            media_updates = {
                ('media', 'camera'): vid, ('media', 'mode'): vmode,
                ('media', 'avant'): _fmt_number(_number(data, 'media_avant', 0, 10, 'Secondes avant le passage')),
                ('media', 'apres'): _fmt_number(_number(data, 'media_apres', 0.5, 20, 'Secondes après le passage')),
                ('media', 'fps'): str(int(_number(data, 'media_fps', 5, 30, 'Images par seconde des clips'))),
                ('media', 'qualite'): quality, ('media', 'dossier'): folder,
            }
        mode = str(data.get('mode_lecture') or 'rapide')
        if mode not in vision.READ_MODES:
            raise ValueError('Mode de lecture : rapide ou precis.')
        zone = data.get('zone')
        if zone:
            if len(zone) != 4 or any(int(v) < 0 for v in zone):
                raise ValueError('Zone analysée invalide.')
            zone = [int(v) for v in zone]
            if zone[2] < 20 or zone[3] < 20:
                raise ValueError('Zone analysée trop petite.')
    except (TypeError, ValueError) as exc:
        return jsonify(error=str(exc)), 400

    old_serial = config.get('rfid', 'port_serie')
    old_camera = config.get('camera', 'camera')
    old_media = (config.get('media', 'camera'), config.get('media', 'qualite'))
    config.save({
        **media_updates,
        ('serveur', 'hote'): '0.0.0.0' if data.get('acces_reseau') else '127.0.0.1',
        ('serveur', 'port'): str(port),
        ('serveur', 'ouvrir_navigateur'): 'oui' if data.get('ouvrir_navigateur') else 'non',
        ('rfid', 'port_serie'): serial_port,
        ('camera', 'camera'): camera,
        ('camera', 'lectures_confirmation'): str(reads),
        ('camera', 'zone'): ','.join(map(str, zone)) if zone else '',
        ('camera', 'mode_lecture'): mode,
        ('course', 'tour_minimum'): _fmt_number(min_lap),
        ('course', 'absence'): _fmt_number(absence),
        ('course', 'ignorer_depart'): _fmt_number(ignore),
    })
    if serial_port != old_serial:
        reader_reconnect.set()          # le lecteur se rouvre sur le nouveau port
    if camera != old_camera:
        vision.reconnect.set()          # la caméra se rouvre
    if (config.get('media', 'camera'), config.get('media', 'qualite')) != old_media:
        media.reconnect.set()           # la caméra vidéo se rouvre
    return jsonify(ok=True, settings=current_settings(), restart_needed=restart_needed())


@app.post('/api/restart')
def restart():
    """Redémarre l'application (nécessaire après un changement d'accès réseau ou de port)."""
    with lock:
        if state['running']:
            return jsonify(error='Arrête la course avant de redémarrer.'), 409
    threading.Timer(0.5, restart_process).start()
    return jsonify(ok=True, port=config.get_int('serveur', 'port', 5000))


def restart_process():
    cameras.shutdown([vision._camera, media._camera])   # libère les caméras pour le nouveau processus
    os.environ['VM_RESTARTED'] = '1'        # pas de nouvel onglet de navigateur
    os.environ['PYINSTALLER_RESET_ENVIRONMENT'] = '1'
    args = [sys.executable] + (sys.argv[1:] if config.FROZEN else sys.argv)
    sys.stdout.flush()
    if sys.platform == 'win32':
        import subprocess
        subprocess.Popen(args)              # os.execv gère mal les espaces sous Windows
        os._exit(0)
    os.execv(sys.executable, args)          # Linux : remplace le processus (même terminal)


@app.post('/api/participants')
def add_participant():
    data = request.get_json(silent=True) or {}
    epc = str(data.get('epc', '')).strip().upper().replace(' ', '')
    name = str(data.get('name', '')).strip()
    if not name or not epc or len(epc) % 2 or any(c not in '0123456789ABCDEF' for c in epc):
        return jsonify(error='Nom ou EPC invalide'), 400
    bib, bib_error = parse_bib(data)
    if bib_error:
        return jsonify(error=bib_error), 400
    with lock:
        if state['running']:
            return jsonify(error='Arrêter la course avant de modifier les participants'), 409
        db = connect_db()
        try:
            db.execute('INSERT INTO participants(epc,name,bib) VALUES (?,?,?) '
                       'ON CONFLICT(epc) DO UPDATE SET name=excluded.name, bib=excluded.bib',
                       (epc, name, bib))
            db.commit()
        except sqlite3.IntegrityError:
            return jsonify(error=BIB_TAKEN), 409
        finally:
            db.close()
    return jsonify(ok=True)


@app.post('/api/start')
def start():
    with lock:
        if state['running']:
            return jsonify(error='Course déjà en cours'), 409
        db = connect_db()
        try:
            people = db.execute('SELECT epc, bib FROM participants').fetchall()
            known_epcs = {epc for epc, _ in people}
            bib_to_epc = {bib: epc for epc, bib in people if bib}
            if not known_epcs:
                return jsonify(error='Ajouter au moins un participant'), 400
            db.execute('DELETE FROM passages')
            db.commit()
        finally:
            db.close()
        state['scan'] = None
        now = time.monotonic()
        state.update(running=True, started_mono=now, started_wall=datetime.now().isoformat(),
                     stopped_elapsed=0.0, last_seen={}, armed={}, last_lap={},
                     laps={}, unknown={}, known_epcs=known_epcs,
                     bib_to_epc=bib_to_epc, last_passage={})
    return jsonify(ok=True)


@app.post('/api/stop')
def stop():
    with lock:
        if state['running']:
            state['stopped_elapsed'] = time.monotonic() - state['started_mono']
            state['running'] = False
    return jsonify(ok=True)




@app.post('/api/participants/rename')
def rename_participant():
    data = request.get_json(silent=True) or {}
    epc = str(data.get('epc', '')).strip().upper()
    name = str(data.get('name', '')).strip()

    if not epc or not name or len(name) > 120:
        return jsonify(error='Nom ou badge invalide.'), 400
    bib, bib_error = parse_bib(data)
    if bib_error:
        return jsonify(error=bib_error), 400

    with lock:
        if state['running']:
            return jsonify(error='Arrête la course avant modification.'), 409

        db = connect_db()
        try:
            if 'bib' in data:
                cur = db.execute('UPDATE participants SET name=?, bib=? WHERE epc=?',
                                 (name, bib, epc))
            else:
                cur = db.execute('UPDATE participants SET name=? WHERE epc=?',
                                 (name, epc))
            if cur.rowcount == 0:
                return jsonify(error='Participant introuvable.'), 404
            db.commit()
        except sqlite3.IntegrityError:
            return jsonify(error=BIB_TAKEN), 409
        finally:
            db.close()

    return jsonify(ok=True)


@app.post('/api/participants/delete')
def delete_participant():
    data = request.get_json(silent=True) or {}
    epc = str(data.get('epc', '')).strip().upper()

    if not epc:
        return jsonify(error='Badge invalide.'), 400

    with lock:
        if state['running']:
            return jsonify(error='Arrête la course avant suppression.'), 409

        db = connect_db()
        try:
            cur = db.execute(
                'DELETE FROM participants WHERE epc=?',
                (epc,)
            )
            if cur.rowcount == 0:
                return jsonify(error='Participant introuvable.'), 404
            db.commit()
        finally:
            db.close()

    return jsonify(ok=True)


def local_ip():
    """Adresse de cet ordinateur sur le réseau (aucun paquet n'est envoyé)."""
    import socket
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(('192.0.2.1', 80))
            return s.getsockname()[0]
    except OSError:
        return None


def already_running(port):
    """Une copie de Vision Marathon répond-elle déjà sur ce port ?"""
    import json
    import urllib.request
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/api/status', timeout=3) as r:
            return 'boot_id' in json.load(r)
    except Exception:
        return False


def open_browser(url, delay=1.5):
    # Sous Linux sans écran (SSH), ne rien ouvrir : sinon un navigateur texte
    # pourrait prendre le contrôle du terminal.
    if sys.platform.startswith('linux') and not (
            os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY')):
        return
    threading.Timer(delay, webbrowser.open, args=(url,)).start()


def reader_worker():
    """Lecteur RFID : relancé automatiquement après une erreur imprévue."""
    import journal
    while True:
        try:
            _reader_worker()
            return
        except Exception as exc:
            journal.log(f'Erreur (Lecteur RFID) : {exc!r}, redémarrage dans 2 s')
            time.sleep(2)


def system_info():
    """Température du processeur (Raspberry Pi / Linux) et espace disque libre."""
    info = {'temperature': None, 'disk_free': None}
    try:
        with open('/sys/class/thermal/thermal_zone0/temp') as f:
            info['temperature'] = round(int(f.read().strip()) / 1000)
    except (OSError, ValueError):
        pass
    try:
        import shutil
        info['disk_free'] = shutil.disk_usage(config.DATA_DIR).free
    except OSError:
        pass
    return info


_watch = {'lock_alerts': 0, 'camera_alerts': set()}


def watchdog():
    """Surveille les blocages et les écrit dans journal.txt (avec l'endroit
    exact du code), pour pouvoir comprendre un problème après coup.
    Affiche aussi « image figée » quand une caméra ne donne plus d'image."""
    while True:
        time.sleep(5)
        if lock.acquire(timeout=10):
            lock.release()
        elif _watch['lock_alerts'] < 5:
            _watch['lock_alerts'] += 1
            journal.dump_threads('le comptage des tours est bloqué depuis plus de 10 s')
        for cam in (vision._camera, media._camera):
            if cam is None:
                continue
            stalled = cam.stalled_for()
            if stalled > cameras.STALL_SECONDS:
                cam.status = f'Image figée depuis {int(stalled)} s (câble / port USB ?)'
                cam._report(cam.status)
                if cam.name not in _watch['camera_alerts']:
                    _watch['camera_alerts'].add(cam.name)
                    journal.dump_threads(f'caméra {cam.name} figée')
            elif cam.name in _watch['camera_alerts']:
                _watch['camera_alerts'].discard(cam.name)       # la caméra est repartie
                if cam.frame is not None and cam.connected_status:
                    cam.on_status(cam.connected_status)
                    journal.log(f'Caméra {cam.name} : images de nouveau reçues')


@app.get('/journal.txt')
def journal_file():
    """Journal de l'application (à envoyer en cas de problème)."""
    from flask import send_file
    if not journal.path().exists():
        journal.log('Journal créé')
        time.sleep(0.3)
    return send_file(journal.path(), mimetype='text/plain', as_attachment=True,
                     download_name='journal_vision_marathon.txt', max_age=0)


def main():
    journal.disable_windows_quick_edit()          # un clic dans la console ne fige plus l'appli
    journal.enable_crash_dump()
    journal.start()
    host = config.get('serveur', 'hote') or '127.0.0.1'
    port = config.get_int('serveur', 'port', 5000)
    url = f'http://127.0.0.1:{port}'
    restarted = os.environ.pop('VM_RESTARTED', None) == '1'

    # Le port d'abord : si l'application tourne déjà, on s'arrête AVANT
    # d'ouvrir le lecteur RFID et les caméras (sinon on les prendrait à l'autre).
    from waitress import create_server            # serveur de production (Windows et Linux)
    server = None
    for attempt in range(15):
        try:
            server = create_server(app, host=host, port=port, threads=24, ident='VisionMarathon',
                                   channel_timeout=30)
            break
        except OSError:
            # Après un redémarrage depuis la page Réglages, l'ancien processus
            # peut encore tenir le port quelques instants.
            if restarted and attempt < 14:
                time.sleep(1)
                continue
            break
    if server is None:
        if already_running(port):
            # Une copie de l'application tourne déjà : on l'ouvre au lieu d'afficher une erreur.
            print(f'Vision Marathon tourne déjà. Ouverture de {url}')
            open_browser(url, delay=0)
            time.sleep(1)
            return
        # Port pris par un autre logiciel : on prend le suivant libre (sans changer les réglages).
        for other in range(port + 1, port + 20):
            if other in BROWSER_BLOCKED_PORTS:
                continue
            try:
                server = create_server(app, host=host, port=other, threads=24, ident='VisionMarathon',
                                       channel_timeout=30)
            except OSError:
                continue
            print(f'Le port {port} est utilisé par un autre logiciel : utilisation du port {other}.')
            port, url = other, f'http://127.0.0.1:{other}'
            break
        if server is None:
            raise OSError(f'aucun port libre entre {port} et {port + 19}')

    connect_db().close()
    threading.Thread(target=reader_worker, daemon=True, name='rfid').start()
    vision.start(on_bib=process_bib, on_status=set_camera_status, is_registered=is_registered)
    media.start(on_saved=save_media, resolve=resolve_epc)
    threading.Thread(target=_init_watchdog, daemon=True, name='init-watchdog').start()
    threading.Thread(target=watchdog, daemon=True, name='watchdog').start()

    journal.log(f'Vision Marathon {config.VERSION} démarré')
    print(f'Vision Marathon {config.VERSION}')
    print(f'Données et réglages : {config.DATA_DIR}')
    print(f'Ouvre {url} dans le navigateur.')
    if host == '0.0.0.0' and local_ip():
        print(f'Depuis un autre appareil du réseau : http://{local_ip()}:{port}')
    print('Ferme cette fenêtre (ou Ctrl+C) pour arrêter.', flush=True)
    if config.get_bool('serveur', 'ouvrir_navigateur') and not restarted:
        open_browser(url)
    RUNNING_SERVER.update(host=host, port=port)
    server.run()


def selftest():
    """Vérifie l'installation sans matériel : pages, base de données, OCR."""
    ok = (config.RESOURCE_DIR / 'templates' / 'index.html').exists()
    print(f'Pages web : {"OK" if ok else "MANQUANTES"}')
    with app.test_client() as client:
        ok &= client.get('/inscription').status_code == 200
    ok &= vision.selftest()
    ok &= media.selftest()
    print('AUTOTEST', 'RÉUSSI' if ok else 'ÉCHOUÉ', flush=True)
    return ok


def wait_before_closing():
    """Sous Windows (double-clic), garder la fenêtre ouverte pour lire le message.
    Dans un terminal (Linux, Pi), inutile : on rend la main tout de suite."""
    if config.FROZEN and sys.platform == 'win32':
        try:
            input('Appuie sur Entrée pour fermer...')
        except (KeyboardInterrupt, EOFError):
            pass


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):      # accents sans erreur dans la console Windows
        try:
            stream.reconfigure(errors='replace')
        except (AttributeError, ValueError):
            pass
    if '--selftest' in sys.argv:
        sys.exit(0 if selftest() else 1)
    try:
        main()
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f'\nERREUR : {exc}')
        print(f'Change « port » dans {config.CONFIG_PATH}, puis relance.')
        wait_before_closing()
        sys.exit(1)
    except Exception:
        import traceback
        traceback.print_exc()
        wait_before_closing()                    # garder la fenêtre ouverte pour lire l'erreur
        sys.exit(1)
