//! Journal : console + journal.txt, sans jamais bloquer le chronométrage
//! (sous Windows, un clic dans la console met l'affichage en pause).

use std::io::Write;
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::OnceLock;

static TX: OnceLock<SyncSender<String>> = OnceLock::new();
const MAX_BYTES: u64 = 2_000_000;

pub fn path() -> std::path::PathBuf {
    crate::config::data_dir().join("journal.txt")
}

pub fn start() {
    let (tx, rx) = sync_channel::<String>(5000);
    let _ = TX.set(tx);
    std::thread::Builder::new().name("journal".into()).spawn(move || {
        for line in rx {
            let p = path();
            if std::fs::metadata(&p).map(|m| m.len() > MAX_BYTES).unwrap_or(false) {
                let _ = std::fs::rename(&p, p.with_file_name("journal.old.txt"));
            }
            if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(&p) {
                let _ = writeln!(f, "{line}");
            }
            println!("{line}"); // seul ce fil peut attendre si la console est bloquée
        }
    }).expect("fil du journal");
}

/// Écrit un message (ne bloque jamais ; ignoré si la file est pleine).
pub fn log(message: impl AsRef<str>) {
    let line = format!("{} {}", chrono::Local::now().format("%Y-%m-%d %H:%M:%S"), message.as_ref());
    match TX.get() {
        Some(tx) => {
            let _ = tx.try_send(line);
        }
        None => println!("{line}"),
    }
}

/// Désactive le mode « Édition rapide » de la console Windows.
#[cfg(windows)]
pub fn disable_quick_edit() {
    #[link(name = "kernel32")]
    extern "system" {
        fn GetStdHandle(n: u32) -> *mut core::ffi::c_void;
        fn GetConsoleMode(h: *mut core::ffi::c_void, mode: *mut u32) -> i32;
        fn SetConsoleMode(h: *mut core::ffi::c_void, mode: u32) -> i32;
    }
    unsafe {
        let h = GetStdHandle((-10i32) as u32); // STD_INPUT_HANDLE
        let mut mode = 0u32;
        if GetConsoleMode(h, &mut mode) != 0 {
            SetConsoleMode(h, (mode & !0x0040) | 0x0080); // sans QUICK_EDIT, avec EXTENDED_FLAGS
        }
    }
}

#[cfg(not(windows))]
pub fn disable_quick_edit() {}
