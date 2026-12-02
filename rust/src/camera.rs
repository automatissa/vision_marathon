//! Caméras USB (bibliothèque nokhwa : V4L2 sous Linux, Media Foundation sous Windows).
//!
//! Les webcams envoient déjà des images JPEG (MJPEG) : on les garde telles
//! quelles pour l'aperçu et les vidéos, sans décodage ni ré-encodage.

use nokhwa::pixel_format::RgbFormat;
use nokhwa::utils::{ApiBackend, CameraFormat, CameraIndex, FrameFormat, RequestedFormat, RequestedFormatType, Resolution};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Condvar, Mutex, OnceLock};
use std::time::{Duration, Instant};

pub static PAUSED: AtomicBool = AtomicBool::new(false); // initialisation : caméras libérées
pub static STOP: AtomicBool = AtomicBool::new(false);
static OPEN_LOCK: Mutex<()> = Mutex::new(()); // une caméra ouverte à la fois (certains pilotes bloquent sinon)
pub const STALL_SECONDS: f64 = 5.0;

/// Horloge de l'application (secondes depuis le démarrage).
pub fn now() -> f64 {
    static START: OnceLock<Instant> = OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_secs_f64()
}

#[derive(Clone)]
pub struct Frame {
    pub jpeg: Arc<Vec<u8>>,
    pub time: f64,
    pub width: u32,
    pub height: u32,
}

#[derive(Default)]
struct Shared {
    status: String,
    connected_status: String,
    frame: Option<Frame>,
    reading_since: Option<f64>,
}

pub struct Camera {
    pub name: &'static str,
    shared: Mutex<Shared>,
    cond: Condvar,
    pub reconnect: AtomicBool,
    device: Box<dyn Fn() -> Option<u32> + Send + Sync>,
    size: Box<dyn Fn() -> (u32, u32) + Send + Sync>,
    fps: Box<dyn Fn() -> u32 + Send + Sync>,
    idle_status: &'static str,
}

/// Valeur de réglage -> numéro de caméra. « 2 », « /dev/video2 », « /dev/v4l/by-id/... ».
pub fn resolve(value: &str) -> Option<u32> {
    let v = value.trim();
    if let Ok(n) = v.parse() {
        return Some(n);
    }
    if v.starts_with("/dev/") {
        let real = std::fs::canonicalize(v).unwrap_or_else(|_| v.into());
        let name = real.file_name()?.to_str()?;
        return name.strip_prefix("video")?.parse().ok();
    }
    None
}

#[derive(serde::Serialize, Clone)]
pub struct CameraEntry {
    pub value: String,
    pub label: String,
}

/// Caméras branchées (pour la page Réglages et l'initialisation).
pub fn list() -> Vec<CameraEntry> {
    let mut out: Vec<CameraEntry> = nokhwa::query(ApiBackend::Auto)
        .unwrap_or_default()
        .into_iter()
        .filter_map(|info| match info.index() {
            CameraIndex::Index(n) => Some(CameraEntry {
                value: n.to_string(),
                label: format!("{} (caméra {n})", info.human_name()),
            }),
            _ => None,
        })
        .collect();
    out.sort_by_key(|c| c.value.parse::<u32>().unwrap_or(u32::MAX));
    out.dedup_by(|a, b| a.value == b.value);
    out
}

fn to_frame(buffer: &nokhwa::Buffer) -> Option<Frame> {
    let jpeg = if buffer.source_frame_format() == FrameFormat::MJPEG {
        crate::jpeg::with_huffman(buffer.buffer().to_vec())
    } else {
        // Caméra sans MJPEG (rare) : on encode nous-mêmes.
        let img = buffer.decode_image::<RgbFormat>().ok()?;
        crate::jpeg::encode_rgb(img.width(), img.height(), img.as_raw(), 85)?
    };
    let (width, height) = crate::jpeg::size(&jpeg)?;
    Some(Frame { jpeg: Arc::new(jpeg), time: now(), width, height })
}

fn open(index: u32, size: (u32, u32), fps: u32) -> Result<nokhwa::Camera, String> {
    let _guard = OPEN_LOCK.lock().unwrap();
    let wanted = CameraFormat::new(Resolution::new(size.0, size.1), FrameFormat::MJPEG, fps);
    let mut cam = nokhwa::Camera::new(
        CameraIndex::Index(index),
        RequestedFormat::new::<RgbFormat>(RequestedFormatType::Closest(wanted)),
    )
    .map_err(|e| e.to_string())?;
    cam.open_stream().map_err(|e| e.to_string())?;
    Ok(cam)
}

/// Prend une image d'une caméra (initialisation). None si elle ne répond pas.
pub fn snapshot(index: u32) -> Option<Vec<u8>> {
    let mut cam = open(index, (640, 480), 15).ok()?;
    let mut last = None;
    for _ in 0..6 {
        // les premières images sont souvent noires
        if let Ok(buf) = cam.frame() {
            last = to_frame(&buf);
        }
    }
    let _ = cam.stop_stream();
    last.map(|f| f.jpeg.as_ref().clone())
}

impl Camera {
    pub fn new(
        name: &'static str,
        idle_status: &'static str,
        device: impl Fn() -> Option<u32> + Send + Sync + 'static,
        size: impl Fn() -> (u32, u32) + Send + Sync + 'static,
        fps: impl Fn() -> u32 + Send + Sync + 'static,
    ) -> Arc<Camera> {
        Arc::new(Camera {
            name,
            shared: Mutex::new(Shared { status: "Initialisation".into(), ..Default::default() }),
            cond: Condvar::new(),
            reconnect: AtomicBool::new(false),
            device: Box::new(device),
            size: Box::new(size),
            fps: Box::new(fps),
            idle_status,
        })
    }

    /// Verrou résistant aux paniques : une erreur dans un fil ne bloque pas les autres.
    fn lock(&self) -> std::sync::MutexGuard<'_, Shared> {
        self.shared.lock().unwrap_or_else(|e| e.into_inner())
    }

    pub fn status(&self) -> String {
        self.lock().status.clone()
    }

    pub fn set_status(&self, s: impl Into<String>) {
        self.lock().status = s.into();
    }

    pub fn frame(&self) -> Option<Frame> {
        self.lock().frame.clone()
    }

    /// Attend une image plus récente que `after` (1 s au plus).
    pub fn next_frame(&self, after: f64) -> Option<Frame> {
        let guard = self.lock();
        let (guard, _) = self
            .cond
            .wait_timeout_while(guard, Duration::from_secs(1), |s| s.frame.as_ref().map_or(true, |f| f.time <= after))
            .unwrap_or_else(|e| e.into_inner());
        guard.frame.clone().filter(|f| f.time > after)
    }

    pub fn stalled_for(&self) -> f64 {
        self.lock().reading_since.map_or(0.0, |t| now() - t)
    }

    pub fn is_released(&self) -> bool {
        let s = self.lock();
        s.frame.is_none() && !s.status.starts_with("Connectée")
    }

    /// Caméra repartie après un blocage : remettre l'état « Connectée ».
    pub fn restore_connected_status(&self) {
        let mut s = self.lock();
        if s.frame.is_some() && !s.connected_status.is_empty() {
            s.status = s.connected_status.clone();
        }
    }

    fn clear(&self) {
        self.lock().frame = None;
    }

    fn wait(&self, seconds: f64) {
        let end = now() + seconds;
        while now() < end && !self.reconnect.load(Ordering::Relaxed) && !STOP.load(Ordering::Relaxed) {
            std::thread::sleep(Duration::from_millis(100));
        }
    }

    /// Lance la caméra. Une panique (pilote) ne l'arrête jamais pour de bon :
    /// elle est notée dans le journal et la caméra redémarre.
    pub fn start(self: &Arc<Self>) {
        let me = self.clone();
        std::thread::Builder::new()
            .name(format!("camera-{}", self.name))
            .spawn(move || loop {
                let inner = me.clone();
                let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| inner.run()));
                if result.is_ok() || STOP.load(Ordering::Relaxed) {
                    break;
                }
                me.clear();
                me.lock().reading_since = None;
                me.set_status("Erreur caméra (nouvel essai dans 2 s)");
                crate::journal::log(format!("Erreur caméra {} : redémarrage", me.name));
                std::thread::sleep(Duration::from_secs(2));
            })
            .expect("fil caméra");
    }

    fn run(&self) {
        while !STOP.load(Ordering::Relaxed) {
            self.reconnect.store(false, Ordering::Relaxed);
            if PAUSED.load(Ordering::Relaxed) {
                self.clear();
                self.set_status("En pause (initialisation des caméras)");
                while PAUSED.load(Ordering::Relaxed) && !STOP.load(Ordering::Relaxed) {
                    std::thread::sleep(Duration::from_millis(200));
                }
                continue;
            }
            let Some(index) = (self.device)() else {
                self.clear();
                self.set_status(self.idle_status);
                self.wait(2.0);
                continue;
            };
            let mut cam = match open(index, (self.size)(), (self.fps)()) {
                Ok(c) => c,
                Err(e) => {
                    self.set_status(format!("Déconnectée : caméra {index} ({e})"));
                    self.wait(2.0);
                    continue;
                }
            };
            let fmt = cam.camera_format();
            let connected = format!(
                "Connectée (caméra {index}, {}×{} {:?})",
                fmt.resolution().width(), fmt.resolution().height(), fmt.format()
            );
            {
                let mut s = self.lock();
                s.status = connected.clone();
                s.connected_status = connected;
            }
            loop {
                if self.reconnect.load(Ordering::Relaxed) || STOP.load(Ordering::Relaxed) || PAUSED.load(Ordering::Relaxed) {
                    break;
                }
                self.lock().reading_since = Some(now());
                let result = cam.frame();
                self.lock().reading_since = None;
                match result.ok().as_ref().and_then(to_frame) {
                    Some(frame) => {
                        self.lock().frame = Some(frame);
                        self.cond.notify_all();
                    }
                    None => {
                        self.set_status("Déconnectée : plus d'image");
                        break;
                    }
                }
            }
            self.clear();
            let _ = cam.stop_stream();
            drop(cam); // toujours libérer la caméra avant de la rouvrir
            if !self.reconnect.load(Ordering::Relaxed) && !PAUSED.load(Ordering::Relaxed) {
                self.wait(2.0);
            }
        }
        self.set_status("Arrêtée");
    }
}
