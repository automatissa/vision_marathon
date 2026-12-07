//! Serveur web : mêmes pages et même API (JSON) que la version Python,
//! pour que l'interface fonctionne sans changement.

use crate::camera::{self, Camera};
use crate::race::{Outcome, Race, Rules, Source};
use crate::{config, db, jpeg, journal, media, system};
use axum::body::Body;
use axum::extract::{Path, Query, State};
use axum::http::{header, StatusCode};
use axum::response::{Html, IntoResponse, Redirect, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

const INDEX: &str = include_str!("../../templates/index.html");
const INSCRIPTION: &str = include_str!("../../templates/inscription.html");
const REGLAGES: &str = include_str!("../../templates/reglages.html");
const MEDIAS: &str = include_str!("../../templates/medias.html");
const INITIALISATION: &str = include_str!("../../templates/initialisation.html");

/// Ports que les navigateurs refusent d'ouvrir (ERR_UNSAFE_PORT).
pub const BROWSER_BLOCKED_PORTS: &[i64] = &[1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000,
    6566, 6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080];

pub struct Scan {
    token: String,
    deadline: f64,
    epcs: HashSet<String>,
    first_seen: Option<f64>,
}

pub struct App {
    pub race: Mutex<Race>,
    pub reader: Mutex<String>,
    pub unknown: Mutex<Vec<(String, String)>>,
    pub scan: Mutex<Option<Scan>>,
    pub reader_reopen: AtomicBool,
    pub bib_camera: Arc<Camera>,
    pub boot_id: String,
    pub running_server: Mutex<Option<(String, i64)>>,
    pub snapshots: Mutex<HashMap<String, Vec<u8>>>,
}

pub type Shared = Arc<App>;

fn lock<T>(m: &Mutex<T>) -> std::sync::MutexGuard<'_, T> {
    m.lock().unwrap_or_else(|e| e.into_inner())
}

fn err(code: StatusCode, msg: impl Into<String>) -> Response {
    (code, Json(json!({ "error": msg.into() }))).into_response()
}

fn ok(v: Value) -> Response {
    Json(v).into_response()
}

pub fn rules() -> Rules {
    Rules {
        min_lap: config::get_f64("course", "tour_minimum", 10.0).max(0.0),
        absence: config::get_f64("course", "absence", 2.0).max(0.0),
        ignore_start: config::get_f64("course", "ignorer_depart", 0.0).max(0.0),
    }
}

// ------------------------------------------------------------------ détections

impl App {
    /// Badge lu par le lecteur RFID.
    pub fn on_epc(&self, epc: String, now: f64) {
        {
            let mut scan = lock(&self.scan);
            let running = lock(&self.race).running;
            if let Some(s) = scan.as_mut() {
                if !running {
                    if now <= s.deadline {
                        s.epcs.insert(epc);
                        s.first_seen.get_or_insert(now);
                    }
                    return;
                }
            }
        }
        let known = {
            let race = lock(&self.race);
            if !race.running {
                return;
            }
            race.known.contains(&epc)
        };
        if !known {
            let mut unknown = lock(&self.unknown);
            unknown.retain(|(e, _)| e != &epc);
            unknown.push((epc, db::now_iso()));
            if unknown.len() > 200 {
                unknown.remove(0);
            }
            return;
        }
        self.detect(&epc, Source::Rfid, now);
    }

    /// Enregistre un tour (RFID ou caméra), avec les mêmes règles pour les deux.
    pub fn detect(&self, epc: &str, source: Source, now: f64) {
        let mut race = lock(&self.race);
        match race.detect(epc, source, now, rules()) {
            Outcome::Ignored => {}
            Outcome::SeenByBoth { passage_id } => {
                if let Ok(d) = db::open() {
                    let _ = d.execute("UPDATE passages SET source='both' WHERE id=?1", [passage_id]);
                }
            }
            Outcome::Lap { lap, lap_seconds, elapsed } => {
                let id = db::open().and_then(|d| db::insert_passage(&d, epc, lap, lap_seconds, elapsed, source.as_str()));
                match id {
                    Ok(id) => {
                        race.confirm_lap(epc, source, now, lap, id);
                        drop(race);
                        media::trigger(now, Some(epc.to_string()), Some(lap), Some(id), "passage");
                        journal::log(format!("TOUR {lap}: {epc} ({}) - {lap_seconds:.2} s", source.as_str()));
                    }
                    Err(e) => journal::log(format!("Erreur base de données : {e}")),
                }
            }
        }
    }
}

// ------------------------------------------------------------------ pages

fn page(html: &'static str) -> Response {
    ([(header::CACHE_CONTROL, "no-store")], Html(html)).into_response()
}

async fn home(Query(q): Query<HashMap<String, String>>) -> Response {
    if !config::get_bool("general", "initialise") && !q.contains_key("passer") {
        return Redirect::to("/initialisation").into_response();
    }
    page(INDEX)
}

// ------------------------------------------------------------------ course

async fn status(State(app): State<Shared>) -> Response {
    let rows = db::open().and_then(|d| db::ranking(&d)).map(|(r, _)| r).unwrap_or_default();
    let now = camera::now();
    let (running, elapsed) = {
        let r = lock(&app.race);
        (r.running, r.elapsed(now))
    };
    let unknown: Vec<String> = lock(&app.unknown).iter().rev().take(10).rev().map(|(e, _)| e.clone()).collect();
    ok(json!({
        "running": running, "elapsed": elapsed, "reader": lock(&app.reader).clone(),
        "camera": format!("{} · lecture des dossards : prévue à l'étape 2 de la version Rust", app.bib_camera.status()),
        "camera_recent": [], "camera_rate": 0, "participants": rows, "unknown": unknown,
        "media": media::status(), "system": system::info(), "boot_id": app.boot_id,
    }))
}

async fn start(State(app): State<Shared>) -> Response {
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Course déjà en cours");
    }
    let d = match db::open() {
        Ok(d) => d,
        Err(e) => return err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string()),
    };
    let people: Vec<(String, Option<String>)> = d
        .prepare("SELECT epc, bib FROM participants").and_then(|mut st| {
            st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect()
        }).unwrap_or_default();
    if people.is_empty() {
        return err(StatusCode::BAD_REQUEST, "Ajouter au moins un participant");
    }
    let _ = d.execute("DELETE FROM passages", []);
    let known = people.iter().map(|(e, _)| e.clone()).collect();
    let bibs = people.iter().filter_map(|(e, b)| b.clone().map(|b| (b, e.clone()))).collect();
    *lock(&app.scan) = None;
    lock(&app.unknown).clear();
    lock(&app.race).start(camera::now(), known, bibs);
    ok(json!({"ok": true}))
}

async fn stop(State(app): State<Shared>) -> Response {
    lock(&app.race).stop(camera::now());
    ok(json!({"ok": true}))
}

// ------------------------------------------------------------------ participants

fn parse_bib(data: &Value) -> Result<Option<String>, String> {
    let raw = data.get("bib").and_then(|v| v.as_str()).unwrap_or("").trim().to_string();
    if raw.is_empty() {
        return Ok(None);
    }
    db::normalize_bib(&raw).map(Some).ok_or_else(|| "Numéro de dossard invalide (chiffres uniquement, 5 au maximum).".into())
}

fn sql_err(e: rusqlite::Error) -> Response {
    if let rusqlite::Error::SqliteFailure(f, _) = &e {
        if f.code == rusqlite::ErrorCode::ConstraintViolation {
            return err(StatusCode::CONFLICT, "Ce numéro de dossard est déjà utilisé.");
        }
    }
    err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string())
}

async fn add_participant(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let epc: String = data["epc"].as_str().unwrap_or("").trim().to_uppercase().replace(' ', "");
    let name = data["name"].as_str().unwrap_or("").trim().to_string();
    if name.is_empty() || epc.is_empty() || epc.len() % 2 == 1 || !epc.chars().all(|c| c.is_ascii_hexdigit()) {
        return err(StatusCode::BAD_REQUEST, "Nom ou EPC invalide");
    }
    let bib = match parse_bib(&data) { Ok(b) => b, Err(e) => return err(StatusCode::BAD_REQUEST, e) };
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrêter la course avant de modifier les participants");
    }
    match db::open().and_then(|d| d.execute(
        "INSERT INTO participants(epc,name,bib) VALUES (?1,?2,?3) ON CONFLICT(epc) DO UPDATE SET name=excluded.name, bib=excluded.bib",
        rusqlite::params![epc, name, bib])) {
        Ok(_) => ok(json!({"ok": true})),
        Err(e) => sql_err(e),
    }
}

async fn rename_participant(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let epc = data["epc"].as_str().unwrap_or("").trim().to_uppercase();
    let name = data["name"].as_str().unwrap_or("").trim().to_string();
    if epc.is_empty() || name.is_empty() || name.chars().count() > 120 {
        return err(StatusCode::BAD_REQUEST, "Nom ou badge invalide.");
    }
    let bib = match parse_bib(&data) { Ok(b) => b, Err(e) => return err(StatusCode::BAD_REQUEST, e) };
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrête la course avant modification.");
    }
    let result = db::open().and_then(|d| if data.get("bib").is_some() {
        d.execute("UPDATE participants SET name=?1, bib=?2 WHERE epc=?3", rusqlite::params![name, bib, epc])
    } else {
        d.execute("UPDATE participants SET name=?1 WHERE epc=?2", rusqlite::params![name, epc])
    });
    match result {
        Ok(0) => err(StatusCode::NOT_FOUND, "Participant introuvable."),
        Ok(_) => ok(json!({"ok": true})),
        Err(e) => sql_err(e),
    }
}

async fn delete_participant(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let epc = data["epc"].as_str().unwrap_or("").trim().to_uppercase();
    if epc.is_empty() {
        return err(StatusCode::BAD_REQUEST, "Badge invalide.");
    }
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrête la course avant suppression.");
    }
    match db::open().and_then(|d| d.execute("DELETE FROM participants WHERE epc=?1", [&epc])) {
        Ok(0) => err(StatusCode::NOT_FOUND, "Participant introuvable."),
        Ok(_) => ok(json!({"ok": true})),
        Err(e) => sql_err(e),
    }
}

// ------------------------------------------------------------------ inscription par scan du badge

async fn scan_start(State(app): State<Shared>) -> Response {
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrête la course avant les inscriptions.");
    }
    let token: String = (0..24).map(|_| format!("{:x}", rand::random::<u8>() % 16)).collect();
    *lock(&app.scan) = Some(Scan { token: token.clone(), deadline: camera::now() + 15.0, epcs: HashSet::new(), first_seen: None });
    ok(json!({"token": token}))
}

fn scan_result(s: &Scan, now: f64) -> &'static str {
    match s.first_seen {
        None if now < s.deadline => "waiting",
        Some(first) if now < (first + 0.8).min(s.deadline) => "waiting",
        _ if s.epcs.is_empty() => "empty",
        _ if s.epcs.len() > 1 => "multiple",
        _ => "ready",
    }
}

async fn scan_status(State(app): State<Shared>, Query(q): Query<HashMap<String, String>>) -> Response {
    let scan = lock(&app.scan);
    let Some(s) = scan.as_ref().filter(|s| q.get("token") == Some(&s.token)) else {
        return err(StatusCode::NOT_FOUND, "Scan expiré ou remplacé.");
    };
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Course en cours.");
    }
    match scan_result(s, camera::now()) {
        "ready" => ok(json!({"status": "ready", "epc": s.epcs.iter().next()})),
        other => ok(json!({"status": other})),
    }
}

async fn scan_confirm(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let name = data["name"].as_str().unwrap_or("").trim().to_string();
    let bib = match parse_bib(&data) { Ok(b) => b, Err(e) => return err(StatusCode::BAD_REQUEST, e) };
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Course en cours.");
    }
    let mut scan = lock(&app.scan);
    let valid = scan.as_ref().map_or(false, |s| {
        Some(s.token.as_str()) == data["token"].as_str() && scan_result(s, camera::now()) == "ready"
    });
    if !valid {
        return err(StatusCode::CONFLICT, "Scan invalide : recommence.");
    }
    if name.is_empty() || name.chars().count() > 120 {
        return err(StatusCode::BAD_REQUEST, "Nom invalide.");
    }
    let epc = scan.as_ref().unwrap().epcs.iter().next().unwrap().clone();
    let d = match db::open() { Ok(d) => d, Err(e) => return sql_err(e) };
    let exists: bool = d.query_row("SELECT 1 FROM participants WHERE epc=?1", [&epc], |_| Ok(true)).unwrap_or(false);
    if exists {
        return err(StatusCode::CONFLICT, "Ce badge est déjà inscrit.");
    }
    if let Err(e) = d.execute("INSERT INTO participants(epc,name,bib) VALUES (?1,?2,?3)", rusqlite::params![epc, name, bib]) {
        return sql_err(e);
    }
    *scan = None;
    ok(json!({"ok": true, "epc": epc}))
}

// ------------------------------------------------------------------ exports CSV

fn csv(filename: String, header_row: &[&str], lines: Vec<Vec<String>>) -> Response {
    let quote = |v: &String| if v.contains(';') || v.contains('"') || v.contains('\n') {
        format!("\"{}\"", v.replace('"', "\"\""))
    } else { v.clone() };
    let mut out = String::from("\u{feff}");
    out += &header_row.join(";");
    out += "\r\n";
    for l in lines {
        out += &l.iter().map(quote).collect::<Vec<_>>().join(";");
        out += "\r\n";
    }
    ([(header::CONTENT_TYPE, "text/csv; charset=utf-8".to_string()),
      (header::CONTENT_DISPOSITION, format!("attachment; filename=\"{filename}\""))], out).into_response()
}

fn stamp() -> String {
    chrono::Local::now().format("%Y-%m-%d_%Hh%M").to_string()
}

async fn export_ranking() -> Response {
    let rows = db::open().and_then(|d| db::ranking(&d)).map(|r| r.0).unwrap_or_default();
    let lines = rows.iter().enumerate().map(|(i, r)| vec![
        (i + 1).to_string(), r.bib.clone().unwrap_or_default(), r.name.clone(), r.epc.clone(), r.laps.to_string(),
        db::fmt_time(r.last_elapsed), db::fmt_time(r.best_lap), db::fmt_time(r.last_lap),
    ]).collect();
    csv(format!("classement_{}.csv", stamp()),
        &["Rang", "Dossard", "Nom", "Badge EPC", "Tours", "Temps au dernier passage", "Meilleur tour", "Dernier tour"], lines)
}

async fn export_passages() -> Response {
    let (rows, by_epc) = db::open().and_then(|d| db::ranking(&d)).unwrap_or_default();
    let label = |s: &str| match s { "rfid" => "RFID", "camera" => "Caméra", "both" => "Les deux", o => o }.to_string();
    let mut lines = vec![];
    for r in &rows {
        for p in by_epc.get(&r.epc).map(|v| v.as_slice()).unwrap_or(&[]) {
            lines.push(vec![r.bib.clone().unwrap_or_default(), r.name.clone(), r.epc.clone(), p.lap.to_string(),
                db::fmt_time(Some(p.lap_seconds)), db::fmt_time(Some(p.elapsed)), p.timestamp.clone(), label(&p.source)]);
        }
    }
    csv(format!("passages_{}.csv", stamp()),
        &["Dossard", "Nom", "Badge EPC", "Tour", "Temps du tour", "Temps depuis le départ", "Heure", "Vu par"], lines)
}

// ------------------------------------------------------------------ aperçus caméras

fn jpeg_response(data: Vec<u8>) -> Response {
    ([(header::CONTENT_TYPE, "image/jpeg"), (header::CACHE_CONTROL, "no-store")], data).into_response()
}

/// Image actuelle (une seule image par requête : aucune connexion ne reste ouverte).
async fn camera_jpg(State(app): State<Shared>) -> Response {
    jpeg_response(app.bib_camera.frame().map(|f| f.jpeg.as_ref().clone()).unwrap_or_else(jpeg::placeholder))
}

async fn media_jpg() -> Response {
    let frame = media::source().and_then(|c| c.frame());
    jpeg_response(frame.map(|f| f.jpeg.as_ref().clone()).unwrap_or_else(jpeg::placeholder))
}

// ------------------------------------------------------------------ vidéos et photos

fn media_paths(id: i64) -> Option<(Option<String>, Option<String>)> {
    db::open().ok()?.query_row("SELECT photo, video FROM medias WHERE id=?1", [id], |r| Ok((r.get(0)?, r.get(1)?))).ok()
}

fn exists(p: &Option<String>) -> bool {
    p.as_ref().map_or(false, |p| std::path::Path::new(p).exists())
}

async fn list_medias(Query(q): Query<HashMap<String, String>>) -> Response {
    let query = q.get("q").map(|s| s.trim().to_string()).unwrap_or_default();
    let d = match db::open() { Ok(d) => d, Err(e) => return sql_err(e) };
    let base = "SELECT id, epc, name, bib, lap, kind, photo, video, duration, created FROM medias";
    let map = |r: &rusqlite::Row| -> rusqlite::Result<Value> {
        let photo: Option<String> = r.get(6)?;
        let video: Option<String> = r.get(7)?;
        Ok(json!({"id": r.get::<_, i64>(0)?, "epc": r.get::<_, Option<String>>(1)?, "name": r.get::<_, Option<String>>(2)?,
            "bib": r.get::<_, Option<String>>(3)?, "lap": r.get::<_, Option<i64>>(4)?, "kind": r.get::<_, String>(5)?,
            "has_photo": exists(&photo), "has_video": exists(&video),
            "duration": r.get::<_, Option<f64>>(8)?.unwrap_or(0.0), "created": r.get::<_, String>(9)?}))
    };
    let items: Vec<Value> = if query.is_empty() {
        d.prepare(&format!("{base} ORDER BY id DESC LIMIT 300"))
            .and_then(|mut st| st.query_map([], map)?.collect()).unwrap_or_default()
    } else {
        let bib = db::normalize_bib(&query).unwrap_or_else(|| query.clone());
        d.prepare(&format!("{base} WHERE bib = ?1 OR name LIKE ?2 OR epc = ?3 ORDER BY id DESC LIMIT 300"))
            .and_then(|mut st| st.query_map(rusqlite::params![bib, format!("%{query}%"), query.to_uppercase()], map)?.collect())
            .unwrap_or_default()
    };
    let (mut bytes, mut files) = (0u64, 0u64);
    fn walk(dir: &std::path::Path, bytes: &mut u64, files: &mut u64) {
        for e in std::fs::read_dir(dir).into_iter().flatten().flatten() {
            let p = e.path();
            if p.is_dir() { walk(&p, bytes, files) } else if let Ok(m) = e.metadata() { *bytes += m.len(); *files += 1; }
        }
    }
    walk(&media::folder(), &mut bytes, &mut files);
    ok(json!({"items": items, "status": media::status(), "disk_bytes": bytes, "files": files,
        "folder": media::folder().to_string_lossy()}))
}

async fn media_photo(Path(id): Path<i64>) -> Response {
    match media_paths(id).and_then(|(p, _)| p).and_then(|p| std::fs::read(p).ok()) {
        Some(data) => ([(header::CONTENT_TYPE, "image/jpeg"), (header::CACHE_CONTROL, "max-age=86400")], data).into_response(),
        None => err(StatusCode::NOT_FOUND, "Photo introuvable."),
    }
}

async fn media_video(Path(id): Path<i64>) -> Response {
    let Some(path) = media_paths(id).and_then(|(_, v)| v) else { return err(StatusCode::NOT_FOUND, "Vidéo introuvable.") };
    let name = std::path::Path::new(&path).file_name().map(|n| n.to_string_lossy().to_string()).unwrap_or_default();
    match std::fs::read(&path) {
        Ok(data) => ([(header::CONTENT_TYPE, "video/x-msvideo".to_string()),
                      (header::CONTENT_DISPOSITION, format!("attachment; filename=\"{name}\""))], data).into_response(),
        Err(_) => err(StatusCode::NOT_FOUND, "Vidéo introuvable."),
    }
}

/// Lecture d'un clip dans la page (flux MJPEG qui s'arrête à la fin du clip).
async fn media_play(Path(id): Path<i64>) -> Response {
    let Some(data) = media_paths(id).and_then(|(_, v)| v).and_then(|p| std::fs::read(p).ok()) else {
        return err(StatusCode::NOT_FOUND, "Vidéo introuvable.");
    };
    let Some((frames, fps)) = crate::avi::read(&data).map(|(f, fps)| (f.into_iter().map(|x| x.to_vec()).collect::<Vec<_>>(), fps)) else {
        return err(StatusCode::NOT_FOUND, "Vidéo illisible.");
    };
    let delay = std::time::Duration::from_secs_f64(1.0 / fps.max(1.0));
    let stream = futures_util::stream::unfold(0usize, move |i| {
        let frame = frames.get(i).cloned();
        async move {
            let frame = frame?;
            if i > 0 {
                tokio::time::sleep(delay).await;
            }
            let mut part = b"--frame\r\nContent-Type: image/jpeg\r\n\r\n".to_vec();
            part.extend_from_slice(&frame);
            part.extend_from_slice(b"\r\n");
            Some((Ok::<_, std::convert::Infallible>(bytes::Bytes::from(part)), i + 1))
        }
    });
    ([(header::CONTENT_TYPE, "multipart/x-mixed-replace; boundary=frame"), (header::CACHE_CONTROL, "no-store")],
     Body::from_stream(stream)).into_response()
}

fn remove_files(paths: &[Option<String>]) {
    for p in paths.iter().flatten() {
        let _ = std::fs::remove_file(p);
    }
}

async fn delete_media(Path(id): Path<i64>) -> Response {
    let Some((photo, video)) = media_paths(id) else { return err(StatusCode::NOT_FOUND, "Introuvable.") };
    remove_files(&[photo, video]);
    let _ = db::open().and_then(|d| d.execute("DELETE FROM medias WHERE id=?1", [id]));
    ok(json!({"ok": true}))
}

async fn delete_all_medias() -> Response {
    let d = match db::open() { Ok(d) => d, Err(e) => return sql_err(e) };
    let rows: Vec<(Option<String>, Option<String>)> = d.prepare("SELECT photo, video FROM medias")
        .and_then(|mut st| st.query_map([], |r| Ok((r.get(0)?, r.get(1)?)))?.collect()).unwrap_or_default();
    for (p, v) in &rows {
        remove_files(&[p.clone(), v.clone()]);
    }
    let _ = d.execute("DELETE FROM medias", []);
    ok(json!({"ok": true, "deleted": rows.len()}))
}

async fn manual_media() -> Response {
    if !media::enabled() {
        return err(StatusCode::CONFLICT, "Aucune caméra vidéo active : choisis-la dans l'initialisation.");
    }
    if !media::trigger(camera::now(), None, None, None, "manuel") {
        return err(StatusCode::CONFLICT, "Enregistrement impossible pour le moment.");
    }
    ok(json!({"ok": true, "seconds": if media::mode() == "video" { media::after() } else { 0.5 }}))
}

// ------------------------------------------------------------------ initialisation des caméras

pub static INIT_SINCE: Mutex<Option<f64>> = Mutex::new(None);

pub fn resume_cameras(app: &App) {
    *lock(&INIT_SINCE) = None;
    camera::PAUSED.store(false, Ordering::Relaxed);
    app.bib_camera.reconnect.store(true, Ordering::Relaxed);
    if let Some(c) = media::OWN_CAMERA.get() {
        c.reconnect.store(true, Ordering::Relaxed);
    }
}

async fn init_scan(State(app): State<Shared>) -> Response {
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrête la course avant l'initialisation.");
    }
    *lock(&INIT_SINCE) = Some(camera::now());
    camera::PAUSED.store(true, Ordering::Relaxed);
    let app2 = app.clone();
    let found = tokio::task::spawn_blocking(move || {
        let end = camera::now() + 5.0;
        while camera::now() < end && !(app2.bib_camera.is_released()
            && media::OWN_CAMERA.get().map_or(true, |c| c.is_released())) {
            std::thread::sleep(std::time::Duration::from_millis(100));
        }
        let mut snaps = HashMap::new();
        let mut found = vec![];
        for (i, cam) in camera::list().into_iter().enumerate() {
            let Some(index) = camera::resolve(&cam.value) else { continue };
            if let Some(jpg) = camera::snapshot(index) {
                snaps.insert(i.to_string(), jpg);
                found.push(json!({"value": cam.value, "label": cam.label,
                    "snapshot": format!("/api/init/snapshot/{i}.jpg?t={}", rand::random::<u32>())}));
            }
        }
        *lock(&app2.snapshots) = snaps;
        found
    }).await.unwrap_or_default();
    let bib = config::get("camera", "camera");
    let bib = if bib.is_empty() || bib == "auto" {
        crate::bib_device().map(|n| n.to_string()).unwrap_or_else(|| "auto".into())
    } else { bib };
    ok(json!({"cameras": found, "current": {"bib": bib, "media": media::role()}, "reader": lock(&app.reader).clone()}))
}

async fn init_snapshot(State(app): State<Shared>, Path(key): Path<String>) -> Response {
    let key = key.trim_end_matches(".jpg").to_string();
    match lock(&app.snapshots).get(&key) {
        Some(jpg) => jpeg_response(jpg.clone()),
        None => err(StatusCode::NOT_FOUND, "Image introuvable."),
    }
}

fn valid_camera_value(v: &str, extra: &[&str]) -> bool {
    extra.contains(&v) || v.chars().all(|c| c.is_ascii_digit()) && !v.is_empty() || v.starts_with("/dev/")
}

async fn init_save(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let bib = data["bib"].as_str().unwrap_or("aucune").trim().to_string();
    let mut vid = data["media"].as_str().unwrap_or("aucune").trim().to_string();
    for v in [&bib, &vid] {
        if !valid_camera_value(v, &["aucune", "auto", "dossards"]) {
            return err(StatusCode::BAD_REQUEST, format!("Caméra invalide : {v}"));
        }
    }
    if vid == bib && bib != "aucune" && bib != "auto" {
        vid = "dossards".into();
    }
    if vid == "dossards" && bib == "aucune" {
        return err(StatusCode::BAD_REQUEST, "« Même caméra que les dossards » demande une caméra de dossards.");
    }
    if let Err(e) = config::save(&[("camera", "camera", bib), ("media", "camera", vid), ("general", "initialise", "oui".into())]) {
        return err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string());
    }
    resume_cameras(&app);
    ok(json!({"ok": true}))
}

async fn init_resume(State(app): State<Shared>) -> Response {
    resume_cameras(&app);
    ok(json!({"ok": true}))
}

async fn init_cancel(State(app): State<Shared>) -> Response {
    let _ = config::save(&[("general", "initialise", "oui".into())]);
    resume_cameras(&app);
    ok(json!({"ok": true}))
}

// ------------------------------------------------------------------ réglages

fn current_settings() -> Value {
    let or_default = |v: String, d: &str| if v.is_empty() { d.to_string() } else { v };
    let port_serie = or_default(config::get("rfid", "port_serie"), "auto");
    let cam = or_default(config::get("camera", "camera"), "auto");
    let mode = if config::get("camera", "mode_lecture") == "precis" { "precis" } else { "rapide" };
    let r = rules();
    json!({
        "acces_reseau": config::get("serveur", "hote") == "0.0.0.0",
        "port": config::get_i64("serveur", "port", 5000),
        "ouvrir_navigateur": config::get_bool("serveur", "ouvrir_navigateur"),
        "port_serie": port_serie, "camera": cam,
        "lectures_confirmation": config::get_i64("camera", "lectures_confirmation", 2),
        "mode_lecture": mode, "zone": config::get_zone(),
        "tour_minimum": r.min_lap, "absence": r.absence, "ignorer_depart": r.ignore_start,
        "media_camera": media::role(), "media_mode": media::mode(), "media_avant": media::before(),
        "media_apres": media::after(), "media_fps": media::fps(), "media_qualite": media::quality(),
        "media_dossier": config::get("media", "dossier"),
    })
}

fn restart_needed(app: &App) -> bool {
    let Some((host, port)) = lock(&app.running_server).clone() else { return false };
    let norm = |h: &str| if h == "0.0.0.0" { "0.0.0.0" } else { "127.0.0.1" };
    norm(&config::get("serveur", "hote")) != norm(&host) || config::get_i64("serveur", "port", 5000) != port
}

async fn get_settings(State(app): State<Shared>) -> Response {
    let ports: Vec<Value> = crate::rfid::list_ports().iter().map(|p| {
        let mut label = p.device.clone();
        if !p.description.is_empty() {
            label += &format!(" – {}", p.description);
        }
        if p.is_known_reader() {
            label += " (lecteur probable)";
        }
        json!({"value": p.device, "label": label})
    }).collect();
    let cameras = tokio::task::spawn_blocking(camera::list).await.unwrap_or_default();
    let size = app.bib_camera.frame().map(|f| vec![f.width, f.height]);
    ok(json!({"settings": current_settings(), "serial_ports": ports, "cameras": cameras, "frame_size": size,
        "restart_needed": restart_needed(&app), "local_ip": system::local_ip(),
        "data_dir": config::data_dir().to_string_lossy(), "version": crate::VERSION}))
}

fn number(data: &Value, key: &str, low: f64, high: f64, label: &str) -> Result<f64, String> {
    let v = match &data[key] {
        Value::Number(n) => n.as_f64(),
        Value::String(s) => s.replace(',', ".").trim().parse().ok(),
        _ => None,
    }.ok_or_else(|| format!("{label} : nombre attendu."))?;
    if v < low || v > high {
        return Err(format!("{label} : entre {low} et {high}."));
    }
    Ok(v)
}

fn fmt_num(v: f64) -> String {
    if v.fract() == 0.0 { format!("{}", v as i64) } else { format!("{v}") }
}

async fn save_settings(State(app): State<Shared>, Json(data): Json<Value>) -> Response {
    let parsed = (|| -> Result<Vec<(&'static str, &'static str, String)>, String> {
        let port = number(&data, "port", 1024.0, 65535.0, "Port de la page web")? as i64;
        if BROWSER_BLOCKED_PORTS.contains(&port) {
            return Err(format!("Port {port} : bloqué par les navigateurs, choisis-en un autre (ex. 5000, 8080)."));
        }
        let reads = number(&data, "lectures_confirmation", 1.0, 5.0, "Lectures de confirmation")? as i64;
        let min_lap = number(&data, "tour_minimum", 1.0, 86400.0, "Temps minimum entre deux tours")?;
        let absence = number(&data, "absence", 0.5, 60.0, "Absence avant un nouveau passage")?;
        let ignore = number(&data, "ignorer_depart", 0.0, 3600.0, "Départ ignoré")?;
        let serial = data["port_serie"].as_str().unwrap_or("auto").trim().chars().take(100).collect::<String>();
        let serial = if serial.is_empty() { "auto".to_string() } else { serial };
        let cam = data["camera"].as_str().unwrap_or("auto").trim().to_string();
        let cam = if cam.is_empty() { "auto".to_string() } else { cam };
        if !valid_camera_value(&cam, &["auto", "aucune"]) {
            return Err("Caméra : « auto », un numéro ou un chemin /dev/...".into());
        }
        let mode = data["mode_lecture"].as_str().unwrap_or("rapide").to_string();
        if mode != "rapide" && mode != "precis" {
            return Err("Mode de lecture : rapide ou precis.".into());
        }
        let zone = match &data["zone"] {
            Value::Array(a) if a.len() == 4 => {
                let z: Vec<i64> = a.iter().filter_map(|v| v.as_f64().map(|f| f as i64)).collect();
                if z.len() != 4 || z.iter().any(|v| *v < 0) {
                    return Err("Zone analysée invalide.".into());
                }
                if z[2] < 20 || z[3] < 20 {
                    return Err("Zone analysée trop petite.".into());
                }
                z.iter().map(|v| v.to_string()).collect::<Vec<_>>().join(",")
            }
            Value::Null => String::new(),
            _ => return Err("Zone analysée invalide.".into()),
        };
        let mut out = vec![
            ("serveur", "hote", if data["acces_reseau"].as_bool().unwrap_or(false) { "0.0.0.0" } else { "127.0.0.1" }.to_string()),
            ("serveur", "port", port.to_string()),
            ("serveur", "ouvrir_navigateur", if data["ouvrir_navigateur"].as_bool().unwrap_or(false) { "oui" } else { "non" }.to_string()),
            ("rfid", "port_serie", serial), ("camera", "camera", cam.clone()),
            ("camera", "lectures_confirmation", reads.to_string()), ("camera", "zone", zone),
            ("camera", "mode_lecture", mode), ("course", "tour_minimum", fmt_num(min_lap)),
            ("course", "absence", fmt_num(absence)), ("course", "ignorer_depart", fmt_num(ignore)),
        ];
        if data.get("media_camera").is_some() {
            let mut vid = data["media_camera"].as_str().unwrap_or("aucune").trim().to_string();
            if vid.is_empty() { vid = "aucune".into(); }
            if !valid_camera_value(&vid, &["aucune", "dossards"]) {
                return Err("Caméra vidéo : « aucune », « dossards », un numéro ou un chemin /dev/...".into());
            }
            if vid == cam && cam != "auto" && cam != "aucune" { vid = "dossards".into(); }
            if vid == "dossards" && cam == "aucune" {
                return Err("« Même caméra que les dossards » demande une caméra de dossards.".into());
            }
            let vmode = data["media_mode"].as_str().unwrap_or("video").to_string();
            if !["video", "photo", "off"].contains(&vmode.as_str()) { return Err("Mode vidéo : video, photo ou off.".into()); }
            let q = data["media_qualite"].as_str().unwrap_or("standard").to_string();
            if q != "standard" && q != "hd" { return Err("Qualité vidéo : standard ou hd.".into()); }
            let folder = data["media_dossier"].as_str().unwrap_or("").trim().to_string();
            if !folder.is_empty() {
                std::fs::create_dir_all(&folder).map_err(|e| format!("Dossier des vidéos inaccessible : {e}"))?;
            }
            out.extend([
                ("media", "camera", vid), ("media", "mode", vmode),
                ("media", "avant", fmt_num(number(&data, "media_avant", 0.0, 10.0, "Secondes avant le passage")?)),
                ("media", "apres", fmt_num(number(&data, "media_apres", 0.5, 20.0, "Secondes après le passage")?)),
                ("media", "fps", (number(&data, "media_fps", 5.0, 30.0, "Images par seconde des clips")? as i64).to_string()),
                ("media", "qualite", q), ("media", "dossier", folder),
            ]);
        }
        Ok(out)
    })();
    let updates = match parsed { Ok(u) => u, Err(e) => return err(StatusCode::BAD_REQUEST, e) };
    let old = (config::get("rfid", "port_serie"), config::get("camera", "camera"),
               config::get("media", "camera"), config::get("media", "qualite"));
    if let Err(e) = config::save(&updates) {
        return err(StatusCode::INTERNAL_SERVER_ERROR, e.to_string());
    }
    if config::get("rfid", "port_serie") != old.0 {
        app.reader_reopen.store(true, Ordering::Relaxed);
    }
    if config::get("camera", "camera") != old.1 {
        app.bib_camera.reconnect.store(true, Ordering::Relaxed);
    }
    if (config::get("media", "camera"), config::get("media", "qualite")) != (old.2, old.3) {
        if let Some(c) = media::OWN_CAMERA.get() { c.reconnect.store(true, Ordering::Relaxed); }
    }
    ok(json!({"ok": true, "settings": current_settings(), "restart_needed": restart_needed(&app)}))
}

async fn restart(State(app): State<Shared>) -> Response {
    if lock(&app.race).running {
        return err(StatusCode::CONFLICT, "Arrête la course avant de redémarrer.");
    }
    std::thread::spawn(|| {
        std::thread::sleep(std::time::Duration::from_millis(500));
        crate::restart_process();
    });
    ok(json!({"ok": true, "port": config::get_i64("serveur", "port", 5000)}))
}

async fn journal_txt() -> Response {
    let data = std::fs::read(journal::path()).unwrap_or_else(|_| b"Journal vide\n".to_vec());
    ([(header::CONTENT_TYPE, "text/plain; charset=utf-8"),
      (header::CONTENT_DISPOSITION, "attachment; filename=\"journal_vision_marathon.txt\"")], data).into_response()
}

pub fn router(app: Shared) -> Router {
    Router::new()
        .route("/", get(home))
        .route("/inscription", get(|| async { page(INSCRIPTION) }))
        .route("/reglages", get(|| async { page(REGLAGES) }))
        .route("/medias", get(|| async { page(MEDIAS) }))
        .route("/initialisation", get(|| async { page(INITIALISATION) }))
        .route("/api/status", get(status))
        .route("/api/start", post(start))
        .route("/api/stop", post(stop))
        .route("/api/participants", post(add_participant))
        .route("/api/participants/rename", post(rename_participant))
        .route("/api/participants/delete", post(delete_participant))
        .route("/api/scan/start", post(scan_start))
        .route("/api/scan/status", get(scan_status))
        .route("/api/scan/confirm", post(scan_confirm))
        .route("/export/classement.csv", get(export_ranking))
        .route("/export/passages.csv", get(export_passages))
        .route("/camera.jpg", get(camera_jpg))
        .route("/media/apercu.jpg", get(media_jpg))
        .route("/api/medias", get(list_medias))
        .route("/medias/{id}/photo.jpg", get(media_photo))
        .route("/medias/{id}/video.avi", get(media_video))
        .route("/medias/{id}/lecture.mjpg", get(media_play))
        .route("/api/medias/{id}/delete", post(delete_media))
        .route("/api/medias/delete-all", post(delete_all_medias))
        .route("/api/medias/trigger", post(manual_media))
        .route("/api/init/scan", post(init_scan))
        .route("/api/init/snapshot/{key}", get(init_snapshot))
        .route("/api/init/save", post(init_save))
        .route("/api/init/resume", post(init_resume))
        .route("/api/init/cancel", post(init_cancel))
        .route("/api/settings", get(get_settings).post(save_settings))
        .route("/api/restart", post(restart))
        .route("/journal.txt", get(journal_txt))
        .with_state(app)
}
