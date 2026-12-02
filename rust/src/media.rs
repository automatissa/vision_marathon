//! Caméra vidéo / photos : à chaque passage, une photo et un clip de quelques
//! secondes AVANT et APRÈS la ligne. Les images JPEG de la caméra sont
//! gardées en mémoire puis écrites telles quelles dans un fichier AVI.

use crate::camera::{self, Camera, Frame};
use crate::config;
use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc::{channel, Sender};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

const BUFFER_EXTRA: f64 = 6.0; // secondes gardées en plus du « avant » (retard de détection)
const MAX_JOBS: usize = 40;
const MIN_FREE_BYTES: u64 = 500_000_000;

pub struct Job {
    pub instant: f64,
    start: f64,
    end: f64,
    frames: Vec<Frame>,
    pub epc: Option<String>,
    pub lap: Option<i64>,
    pub passage_id: Option<i64>,
    pub kind: &'static str,
    video: bool,
    created: chrono::DateTime<chrono::Local>,
}

#[derive(Default)]
struct State {
    buffer: VecDeque<Frame>,
    jobs: Vec<Job>,
    last_error: Option<String>,
}

static STATE: Mutex<Option<State>> = Mutex::new(None);
static SAVED: AtomicUsize = AtomicUsize::new(0);
static WRITER: OnceLock<Mutex<Sender<Job>>> = OnceLock::new();
pub static OWN_CAMERA: OnceLock<Arc<Camera>> = OnceLock::new();
pub static BIB_CAMERA: OnceLock<Arc<Camera>> = OnceLock::new();

fn with_state<R>(f: impl FnOnce(&mut State) -> R) -> R {
    let mut g = STATE.lock().unwrap_or_else(|e| e.into_inner());
    f(g.get_or_insert_with(State::default))
}

// ------------------------------------------------------------------ réglages

pub fn mode() -> String {
    let m = config::get("media", "mode");
    if ["video", "photo", "off"].contains(&m.as_str()) { m } else { "video".into() }
}
pub fn role() -> String {
    let r = config::get("media", "camera");
    if r.is_empty() { "aucune".into() } else { r }
}
pub fn enabled() -> bool {
    !role().eq_ignore_ascii_case("aucune") && mode() != "off"
}
pub fn before() -> f64 {
    config::get_f64("media", "avant", 2.0).clamp(0.0, 10.0)
}
pub fn after() -> f64 {
    config::get_f64("media", "apres", 3.0).clamp(0.5, 20.0)
}
pub fn fps() -> u32 {
    config::get_i64("media", "fps", 15).clamp(5, 30) as u32
}
pub fn quality() -> String {
    let q = config::get("media", "qualite");
    if q == "hd" { q } else { "standard".into() }
}
pub fn size() -> (u32, u32) {
    if quality() == "hd" { (1280, 720) } else { (640, 480) }
}
pub fn folder() -> PathBuf {
    let custom = config::get("media", "dossier");
    if custom.is_empty() { config::data_dir().join("medias") } else { PathBuf::from(custom) }
}
/// Numéro de la caméra vidéo (None : aucune ou partagée avec les dossards).
pub fn device() -> Option<u32> {
    let r = role();
    if r.eq_ignore_ascii_case("aucune") || r.eq_ignore_ascii_case("dossards") {
        return None;
    }
    camera::resolve(&r)
}

pub fn source() -> Option<Arc<Camera>> {
    if role().eq_ignore_ascii_case("dossards") { BIB_CAMERA.get().cloned() } else { OWN_CAMERA.get().cloned() }
}

pub fn status() -> serde_json::Value {
    let own = OWN_CAMERA.get().map(|c| c.status()).unwrap_or_default();
    let mut text = if role().eq_ignore_ascii_case("aucune") {
        "Non utilisée".to_string()
    } else if role().eq_ignore_ascii_case("dossards") {
        "Utilise la caméra des dossards".to_string()
    } else {
        own
    };
    if mode() == "off" && !role().eq_ignore_ascii_case("aucune") {
        text.push_str(" · enregistrement désactivé");
    }
    let (recording, error) = with_state(|s| (s.jobs.len(), s.last_error.clone()));
    serde_json::json!({
        "status": text, "recording": recording, "saved": SAVED.load(Ordering::Relaxed),
        "error": error, "mode": mode(), "enabled": enabled(),
    })
}

fn free_bytes() -> Option<u64> {
    let mut dir = folder();
    while !dir.exists() {
        dir = dir.parent()?.to_path_buf();
    }
    crate::system::free_space(&dir)
}

// ------------------------------------------------------------------ enregistrement

/// Demande une photo / un clip autour de `instant` (horloge camera::now()).
pub fn trigger(instant: f64, epc: Option<String>, lap: Option<i64>, passage_id: Option<i64>, kind: &'static str) -> bool {
    if !enabled() {
        return false;
    }
    if let Some(free) = free_bytes() {
        if free < MIN_FREE_BYTES {
            with_state(|s| s.last_error = Some(format!(
                "Disque presque plein ({} Mo libres) : enregistrement arrêté", free / 1_000_000)));
            return false;
        }
    }
    let video = mode() == "video";
    let (b, a) = if video { (before(), after()) } else { (0.0, 0.5) };
    with_state(|s| {
        if s.jobs.len() >= MAX_JOBS {
            s.last_error = Some("Trop de passages en même temps : clip ignoré".into());
            return false;
        }
        let frames = s.buffer.iter().filter(|f| f.time >= instant - b).cloned().collect();
        s.jobs.push(Job {
            instant, start: instant - b, end: instant + a, frames, epc, lap, passage_id, kind, video,
            created: chrono::Local::now(),
        });
        true
    })
}

fn finish_jobs(now: f64, force: bool) {
    let done: Vec<Job> = with_state(|s| {
        let (done, keep): (Vec<Job>, Vec<Job>) =
            s.jobs.drain(..).partition(|j| force || now > j.end + 1.0 || (now > j.end && !j.frames.is_empty()));
        s.jobs = keep;
        done
    });
    if let Some(tx) = WRITER.get() {
        let tx = tx.lock().unwrap_or_else(|e| e.into_inner());
        for job in done {
            let _ = tx.send(job);
        }
    }
}

fn keep(frame: Frame) {
    let keep_for = before() + BUFFER_EXTRA;
    with_state(|s| {
        for job in s.jobs.iter_mut() {
            if job.start <= frame.time && frame.time <= job.end {
                job.frames.push(frame.clone());
            }
        }
        s.buffer.push_back(frame.clone());
        while s.buffer.front().map_or(false, |f| frame.time - f.time > keep_for) {
            s.buffer.pop_front();
        }
    });
    finish_jobs(frame.time, false);
}

fn capture_loop() {
    let mut last = 0.0;
    let mut kept = 0.0;
    loop {
        finish_jobs(camera::now(), false);
        let src = source();
        if src.is_none() || !enabled() {
            finish_jobs(0.0, true); // caméra retirée : on écrit ce qui a été filmé
            with_state(|s| s.buffer.clear());
            std::thread::sleep(Duration::from_millis(500));
            continue;
        }
        let Some(frame) = src.unwrap().next_frame(last) else { continue };
        last = frame.time;
        if frame.time - kept < 1.0 / fps() as f64 - 0.005 {
            continue; // cadence choisie (ex. 15 images/s)
        }
        kept = frame.time;
        keep(frame);
    }
}

fn safe(text: &str) -> String {
    text.chars().map(|c| if c.is_alphanumeric() || c == '-' || c == '_' { c } else { '-' }).take(40).collect()
}

/// Écrit la photo (image la plus proche du passage) et la vidéo AVI.
pub fn write_job(mut job: Job) -> Result<serde_json::Value, String> {
    job.frames.sort_by(|a, b| a.time.total_cmp(&b.time));
    if job.frames.is_empty() {
        return Err("Aucune image pour ce passage (caméra vidéo déconnectée ?)".into());
    }
    let (name, bib) = match &job.epc {
        Some(epc) => crate::db::open().ok().and_then(|db| crate::db::participant(&db, epc).ok().flatten())
            .map(|(n, b)| (Some(n), b)).unwrap_or((None, None)),
        None => (None, None),
    };
    let mut base = job.created.format("%H%M%S").to_string();
    if let Some(b) = &bib {
        base += &format!("_dossard-{}", safe(b));
    } else if job.kind == "manuel" {
        base += "_manuel";
    }
    if let Some(l) = job.lap {
        base += &format!("_tour-{l}");
    }
    let dir = folder().join(job.created.format("%Y-%m-%d").to_string());
    std::fs::create_dir_all(&dir).map_err(|e| e.to_string())?;
    let mut stem = base.clone();
    let mut n = 1;
    while dir.join(format!("{stem}.jpg")).exists() {
        n += 1;
        stem = format!("{base}_{n}");
    }
    let photo = job.frames.iter()
        .min_by(|a, b| (a.time - job.instant).abs().total_cmp(&(b.time - job.instant).abs())).unwrap();
    let photo_path = dir.join(format!("{stem}.jpg"));
    std::fs::write(&photo_path, photo.jpeg.as_slice()).map_err(|e| e.to_string())?;
    let mut video_path = None;
    let mut duration = 0.0;
    if job.video && job.frames.len() >= 2 {
        let (w, h) = (job.frames[0].width, job.frames[0].height);
        let frames: Vec<&Frame> = job.frames.iter().filter(|f| f.width == w && f.height == h).collect();
        duration = frames.last().unwrap().time - frames[0].time;
        let rate = if duration > 0.0 { ((frames.len() - 1) as f64 / duration).max(1.0) } else { fps() as f64 };
        let path = dir.join(format!("{stem}.avi"));
        let mut file = std::io::BufWriter::new(std::fs::File::create(&path).map_err(|e| e.to_string())?);
        let data: Vec<&[u8]> = frames.iter().map(|f| f.jpeg.as_slice()).collect();
        crate::avi::write(&mut file, &data, w, h, rate).map_err(|e| e.to_string())?;
        video_path = Some(path);
    }
    let item = serde_json::json!({
        "epc": job.epc, "name": name, "bib": bib, "lap": job.lap, "passage_id": job.passage_id,
        "kind": job.kind, "photo": photo_path.to_string_lossy(),
        "video": video_path.map(|p| p.to_string_lossy().to_string()),
        "duration": (duration * 100.0).round() / 100.0,
        "created": job.created.format("%Y-%m-%dT%H:%M:%S").to_string(),
    });
    let db = crate::db::open().map_err(|e| e.to_string())?;
    db.execute(
        "INSERT INTO medias (epc, name, bib, lap, passage_id, kind, photo, video, duration, created) VALUES (?1,?2,?3,?4,?5,?6,?7,?8,?9,?10)",
        rusqlite::params![item["epc"].as_str(), item["name"].as_str(), item["bib"].as_str(), item["lap"].as_i64(),
            item["passage_id"].as_i64(), job.kind, item["photo"].as_str(), item["video"].as_str(),
            item["duration"].as_f64(), item["created"].as_str()],
    ).map_err(|e| e.to_string())?;
    SAVED.fetch_add(1, Ordering::Relaxed);
    Ok(item)
}

fn spawn_supervised(name: &str, f: fn()) {
    let name = name.to_string();
    std::thread::Builder::new().name(name.clone()).spawn(move || loop {
        if std::panic::catch_unwind(f).is_ok() {
            break;
        }
        crate::journal::log(format!("Erreur ({name}) : redémarrage dans 2 s"));
        std::thread::sleep(Duration::from_secs(2));
    }).expect("fil vidéo");
}

pub fn start(bib_camera: Arc<Camera>) -> Arc<Camera> {
    let _ = BIB_CAMERA.set(bib_camera);
    let cam = Camera::new("video", "Non utilisée", device, size, || fps().max(15));
    cam.start();
    let _ = OWN_CAMERA.set(cam.clone());
    let (tx, rx) = channel::<Job>();
    let _ = WRITER.set(Mutex::new(tx));
    let rx = Mutex::new(rx);
    std::thread::Builder::new().name("media-writer".into()).spawn(move || {
        let rx = rx.lock().unwrap();
        for job in rx.iter() {
            match std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| write_job(job))) {
                Ok(Ok(_)) => with_state(|s| s.last_error = None),
                Ok(Err(e)) => with_state(|s| s.last_error = Some(format!("Erreur d'enregistrement : {e}"))),
                Err(_) => crate::journal::log("Erreur (écriture vidéo) : panique évitée"),
            }
        }
    }).expect("fil écriture");
    spawn_supervised("media-capture", capture_loop);
    cam
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(t: f64) -> Frame {
        let shade = ((t * 10.0) as u32 % 250) as u8;
        let jpeg = crate::jpeg::encode_rgb(64, 48, &vec![shade; 64 * 48 * 3], 80).unwrap();
        Frame { jpeg: Arc::new(jpeg), time: t, width: 64, height: 48 }
    }

    #[test]
    fn clip_has_before_and_after_and_photo_at_passage() {
        let dir = std::env::temp_dir().join(format!("vm_media_test_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::env::set_var("VM_DATA_DIR", &dir);
        config::load();
        config::save(&[("media", "camera", "0".into()), ("media", "mode", "video".into()),
                       ("media", "avant", "2".into()), ("media", "apres", "3".into())]).unwrap();
        let db = crate::db::open().unwrap();
        db.execute("INSERT INTO participants(epc,name,bib) VALUES ('E1','Awa','7')", []).unwrap();
        let (tx, rx) = channel::<Job>();          // même file d'attente que le fil d'écriture de l'appli
        let _ = WRITER.set(Mutex::new(tx));
        // 4 s d'images avant le passage (mémoire tampon), à 15 images/s
        let mut t = 6.0;
        while t < 10.0 { keep(frame(t)); t += 1.0 / 15.0; }
        assert!(trigger(10.0, Some("E1".into()), Some(3), Some(1), "passage"));
        while t < 14.5 { keep(frame(t)); t += 1.0 / 15.0; }
        assert!(with_state(|s| s.jobs.is_empty()), "clip terminé après les 3 s");
        let jobs: Vec<Job> = rx.try_iter().collect();
        let mut items = vec![];
        for job in jobs { items.push(write_job(job).unwrap()); }
        assert_eq!(items.len(), 1, "un clip");
        let item = &items[0];
        assert_eq!(item["bib"], "7");
        let video = item["video"].as_str().unwrap();
        assert!(video.contains("_dossard-7_tour-3.avi"), "{video}");
        let data = std::fs::read(video).unwrap();
        let (frames, fps) = crate::avi::read(&data).unwrap();
        assert!((74..=77).contains(&frames.len()), "{} images (2 s avant + 3 s après à 15 i/s)", frames.len());
        assert!((fps - 15.0).abs() < 0.5, "cadence {fps}");
        let dur = item["duration"].as_f64().unwrap();
        assert!((4.8..=5.1).contains(&dur), "durée {dur}");
        let photo = std::fs::read(item["photo"].as_str().unwrap()).unwrap();
        // la luminosité des images de test vaut 10 × l'instant : ~100 au moment du passage
        let px = image::load_from_memory(&photo).unwrap().to_rgb8().get_pixel(10, 10)[0] as i32;
        assert!((97..=103).contains(&px), "photo prise au moment du passage (luminosité {px})");
        let _ = std::fs::remove_dir_all(&dir);
    }
}
