//! Vision Marathon (version Rust) : chronométrage RFID + caméras.
//!
//! Même interface, même config.ini et même competition.db que la version Python.

mod avi;
mod camera;
mod config;
mod db;
mod jpeg;
mod journal;
mod media;
mod race;
mod rfid;
mod system;
mod web;

use std::sync::atomic::Ordering;
use std::sync::{Arc, Mutex};
use std::time::Duration;

pub const VERSION: &str = match option_env!("VM_VERSION") {
    Some(v) => v,
    None => env!("CARGO_PKG_VERSION"),
};

/// Caméra des dossards : réglage, ou en automatique la première caméra qui
/// n'est pas celle des vidéos.
pub fn bib_device() -> Option<u32> {
    let value = config::get("camera", "camera");
    if value.eq_ignore_ascii_case("aucune") {
        return None;
    }
    if !value.is_empty() && !value.eq_ignore_ascii_case("auto") {
        return camera::resolve(&value);
    }
    let media_dev = media::device();
    camera::list().iter().filter_map(|c| camera::resolve(&c.value)).find(|n| Some(*n) != media_dev)
}

/// Redémarre l'application (changement d'accès réseau ou de port).
pub fn restart_process() {
    camera::STOP.store(true, Ordering::Relaxed);
    std::thread::sleep(Duration::from_millis(1500)); // laisse les caméras se libérer
    let exe = std::env::current_exe().expect("exécutable");
    let args: Vec<String> = std::env::args().skip(1).collect();
    let mut cmd = std::process::Command::new(exe);
    cmd.args(args).env("VM_RESTARTED", "1");
    #[cfg(unix)]
    {
        use std::os::unix::process::CommandExt;
        let e = cmd.exec(); // remplace le processus (même terminal)
        journal::log(format!("Redémarrage impossible : {e}"));
    }
    #[cfg(not(unix))]
    {
        let _ = cmd.spawn();
        std::process::exit(0);
    }
}

fn spawn_supervised(name: &str, f: impl Fn() + Send + Sync + 'static) {
    let name = name.to_string();
    let f = Arc::new(f);
    std::thread::Builder::new().name(name.clone()).spawn(move || loop {
        let g = f.clone();
        if std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| g())).is_ok() {
            break;
        }
        journal::log(format!("Erreur ({name}) : redémarrage dans 2 s"));
        std::thread::sleep(Duration::from_secs(2));
    }).expect("fil");
}

/// Surveille les caméras figées et l'initialisation abandonnée.
fn watchdog(app: web::Shared) {
    let mut alerted = std::collections::HashSet::new();
    loop {
        std::thread::sleep(Duration::from_secs(5));
        let cams: Vec<Arc<camera::Camera>> =
            std::iter::once(app.bib_camera.clone()).chain(media::OWN_CAMERA.get().cloned()).collect();
        for cam in cams {
            let stalled = cam.stalled_for();
            if stalled > camera::STALL_SECONDS {
                cam.set_status(format!("Image figée depuis {} s (câble / port USB ?)", stalled as i64));
                if alerted.insert(cam.name) {
                    journal::log(format!("DIAGNOSTIC : caméra {} figée", cam.name));
                }
            } else if alerted.remove(cam.name) {
                cam.restore_connected_status();
                journal::log(format!("Caméra {} : images de nouveau reçues", cam.name));
            }
        }
        // Page d'initialisation fermée sans valider : les caméras reprennent après 5 min.
        let since = *web::INIT_SINCE.lock().unwrap_or_else(|e| e.into_inner());
        if since.map_or(false, |t| camera::now() - t > 300.0) {
            web::resume_cameras(&app);
        }
    }
}

fn selftest() -> bool {
    let mut ok = true;
    let check = |label: &str, cond: bool| {
        println!("{} {label}", if cond { "OK   " } else { "ÉCHEC" });
        cond
    };
    let img = jpeg::encode_rgb(64, 48, &vec![120u8; 64 * 48 * 3], 80).unwrap_or_default();
    ok &= check("encodage JPEG", jpeg::size(&img) == Some((64, 48)));
    let mut file = vec![];
    ok &= check("écriture vidéo AVI", avi::write(&mut file, &[&img, &img], 64, 48, 15.0).is_ok());
    ok &= check("relecture vidéo AVI", avi::read(&file).map(|(f, _)| f.len()) == Some(2));
    let dir = std::env::temp_dir().join(format!("vm_selftest_{}", std::process::id()));
    let _ = std::fs::create_dir_all(&dir);
    std::env::set_var("VM_DATA_DIR", &dir);
    config::load();
    ok &= check("base de données", db::open().and_then(|d| db::ranking(&d)).is_ok());
    let cams = camera::list();
    println!("      caméras détectées : {}", cams.len());
    println!("      ports série : {}", rfid::list_ports().len());
    let _ = std::fs::remove_dir_all(&dir);
    println!("AUTOTEST {}", if ok { "RÉUSSI" } else { "ÉCHOUÉ" });
    ok
}

/// Une copie de Vision Marathon répond-elle déjà sur ce port ?
fn already_running(port: i64) -> bool {
    use std::io::{Read, Write};
    let addr = std::net::SocketAddr::from(([127, 0, 0, 1], port as u16));
    let Ok(mut s) = std::net::TcpStream::connect_timeout(&addr, Duration::from_secs(2)) else { return false };
    let _ = s.set_read_timeout(Some(Duration::from_secs(3)));
    if s.write_all(b"GET /api/status HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n").is_err() {
        return false;
    }
    let mut body = String::new();
    let _ = s.read_to_string(&mut body);
    body.contains("\"boot_id\"")
}

fn open_browser(url: &str) {
    #[cfg(target_os = "linux")]
    if std::env::var_os("DISPLAY").is_none() && std::env::var_os("WAYLAND_DISPLAY").is_none() {
        return; // pas d'écran (SSH) : ne rien ouvrir
    }
    let url = url.to_string();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_millis(1200));
        let _ = webbrowser::open(&url);
    });
}

fn main() {
    if std::env::args().any(|a| a == "--selftest") {
        std::process::exit(if selftest() { 0 } else { 1 });
    }
    journal::disable_quick_edit();
    config::load();
    journal::start();
    camera::now(); // démarre l'horloge
    let host = { let h = config::get("serveur", "hote"); if h.is_empty() { "127.0.0.1".into() } else { h } };
    let mut port = config::get_i64("serveur", "port", 5000);
    let restarted = std::env::var("VM_RESTARTED").as_deref() == Ok("1");
    std::env::remove_var("VM_RESTARTED");

    let rt = tokio::runtime::Builder::new_multi_thread().enable_all().build().expect("tokio");
    // Le port d'abord : si l'application tourne déjà, on s'arrête AVANT
    // d'ouvrir le lecteur RFID et les caméras.
    let listener = rt.block_on(async {
        let mut last = None;
        for _ in 0..15 {
            match tokio::net::TcpListener::bind((host.as_str(), port as u16)).await {
                Ok(l) => return Ok(l),
                Err(e) if restarted => { last = Some(e); tokio::time::sleep(Duration::from_secs(1)).await; }
                Err(e) => return Err(e),
            }
        }
        Err(last.unwrap())
    });
    let listener = match listener {
        Ok(l) => l,
        Err(_) if already_running(port) => {
            // Une copie tourne déjà : on l'ouvre au lieu d'afficher une erreur.
            let url = format!("http://127.0.0.1:{port}");
            println!("Vision Marathon tourne déjà. Ouverture de {url}");
            let _ = webbrowser::open(&url);
            std::process::exit(0);
        }
        Err(e) => {
            // Port pris par un autre logiciel : le suivant libre (sans changer les réglages).
            let free = rt.block_on(async {
                for other in port + 1..port + 20 {
                    if web::BROWSER_BLOCKED_PORTS.contains(&other) { continue; }
                    if let Ok(l) = tokio::net::TcpListener::bind((host.as_str(), other as u16)).await {
                        return Some((other, l));
                    }
                }
                None
            });
            match free {
                Some((other, l)) => {
                    println!("Le port {port} est utilisé par un autre logiciel : utilisation du port {other}.");
                    port = other;
                    l
                }
                None => {
                    eprintln!("\nERREUR : {e}\nChange « port » dans {}, puis relance.", config::config_path().display());
                    #[cfg(windows)]
                    {
                        eprintln!("Appuie sur Entrée pour fermer...");
                        let _ = std::io::stdin().read_line(&mut String::new());
                    }
                    std::process::exit(1);
                }
            }
        }
    };

    if let Err(e) = db::open() {
        eprintln!("ERREUR base de données : {e}");
        std::process::exit(1);
    }
    let bib_camera = camera::Camera::new(
        "dossards", "Non utilisée (aucune caméra de dossards choisie)", bib_device, || (1280, 720), || 15);
    bib_camera.start();
    let app: web::Shared = Arc::new(web::App {
        race: Mutex::new(race::Race::default()),
        reader: Mutex::new("Initialisation".into()),
        unknown: Mutex::new(vec![]),
        scan: Mutex::new(None),
        reader_reopen: Default::default(),
        bib_camera: bib_camera.clone(),
        boot_id: format!("{:08x}", rand::random::<u32>()),
        running_server: Mutex::new(Some((host.clone(), port))),
        snapshots: Mutex::new(Default::default()),
    });
    media::start(bib_camera);

    let a = app.clone();
    spawn_supervised("rfid", move || {
        let (a1, a2, a3, a4) = (a.clone(), a.clone(), a.clone(), a.clone());
        rfid::run(
            || config::get("rfid", "port_serie"),
            move |epc, _| a1.on_epc(epc, camera::now()),
            move |s| *a2.reader.lock().unwrap_or_else(|e| e.into_inner()) = s,
            move || a3.reader_reopen.swap(false, Ordering::Relaxed),
            move || a4.race.lock().unwrap_or_else(|e| e.into_inner()).rearm_absent(camera::now(), web::rules().absence),
        );
    });
    let a = app.clone();
    std::thread::Builder::new().name("watchdog".into()).spawn(move || watchdog(a)).expect("fil");

    let url = format!("http://127.0.0.1:{port}");
    journal::log(format!("Vision Marathon {VERSION} (Rust) démarré"));
    println!("Vision Marathon {VERSION} (version Rust)");
    println!("Données et réglages : {}", config::data_dir().display());
    println!("Ouvre {url} dans le navigateur.");
    if host == "0.0.0.0" {
        if let Some(ip) = system::local_ip() {
            println!("Depuis un autre appareil du réseau : http://{ip}:{port}");
        }
    }
    println!("Ferme cette fenêtre (ou Ctrl+C) pour arrêter.");
    if config::get_bool("serveur", "ouvrir_navigateur") && !restarted {
        open_browser(&url);
    }
    rt.block_on(async move {
        if let Err(e) = axum::serve(listener, web::router(app)).await {
            journal::log(format!("Erreur du serveur web : {e}"));
        }
    });
}
