//! Réglages : même fichier config.ini que la version Python (mêmes sections,
//! mêmes clés), pour pouvoir passer d'une version à l'autre sans rien perdre.

use std::collections::BTreeMap;
use std::path::PathBuf;
use std::sync::{OnceLock, RwLock};

pub const DEFAULTS: &[(&str, &str, &str)] = &[
    ("serveur", "hote", "127.0.0.1"),
    ("serveur", "port", "5000"),
    ("serveur", "ouvrir_navigateur", "oui"),
    ("rfid", "port_serie", "auto"),
    ("camera", "camera", "auto"),
    ("camera", "lectures_confirmation", "2"),
    ("camera", "zone", ""),
    ("camera", "mode_lecture", "rapide"),
    ("course", "tour_minimum", "10"),
    ("course", "absence", "2"),
    ("course", "ignorer_depart", "0"),
    ("media", "camera", "aucune"),
    ("media", "mode", "video"),
    ("media", "avant", "2"),
    ("media", "apres", "3"),
    ("media", "fps", "15"),
    ("media", "qualite", "standard"),
    ("media", "dossier", ""),
    ("general", "initialise", "non"),
];

const TEMPLATE: &str = "\
; Réglages de Vision Marathon.
; Le plus simple est de les modifier dans l'application : page « Réglages ».

[serveur]
; 127.0.0.1 = seulement cet ordinateur ; 0.0.0.0 = accessible depuis le réseau
hote = {serveur.hote}
port = {serveur.port}
; Ouvrir le navigateur au lancement (oui / non)
ouvrir_navigateur = {serveur.ouvrir_navigateur}

[rfid]
; auto, ou COM3 (Windows), /dev/ttyUSB0 (Linux, Raspberry Pi)
port_serie = {rfid.port_serie}

[camera]
; auto, aucune, ou 0, 1, 2... ou /dev/video0 (Linux)
camera = {camera.camera}
; Lectures identiques avant de compter un dossard (1 pour des cyclistes rapides)
lectures_confirmation = {camera.lectures_confirmation}
; Zone analysée : x,y,largeur,hauteur en pixels. Vide = image entière.
zone = {camera.zone}
; rapide (recommandé : plus d'images analysées par seconde) ou precis
mode_lecture = {camera.mode_lecture}

[course]
; Temps minimum entre deux tours d'un même participant (secondes)
tour_minimum = {course.tour_minimum}
; Absence nécessaire devant l'antenne / la caméra avant un nouveau passage (secondes)
absence = {course.absence}
; Ignorer les détections pendant les N premières secondes (départ sur la ligne)
ignorer_depart = {course.ignorer_depart}

[media]
; Caméra vidéo / photos : aucune, dossards (même caméra que les dossards),
; ou 0, 1, 2... Se choisit dans la page Initialisation.
camera = {media.camera}
; video (photo + clip), photo (photo seule) ou off
mode = {media.mode}
; Secondes de vidéo avant et après le passage
avant = {media.avant}
apres = {media.apres}
; Images par seconde des clips
fps = {media.fps}
; standard (640x480) ou hd (1280x720)
qualite = {media.qualite}
; Dossier des vidéos et photos. Vide = dossier « medias » à côté de l'application.
dossier = {media.dossier}

[general]
; oui quand l'initialisation des caméras a été faite
initialise = {general.initialise}
";

type Values = BTreeMap<(String, String), String>;

static VALUES: OnceLock<RwLock<Values>> = OnceLock::new();
static DATA_DIR: OnceLock<PathBuf> = OnceLock::new();

/// Dossier des données : à côté de l'exécutable.
pub fn data_dir() -> PathBuf {
    DATA_DIR
        .get_or_init(|| {
            if let Ok(dir) = std::env::var("VM_DATA_DIR") {
                return PathBuf::from(dir); // tests
            }
            std::env::current_exe()
                .ok()
                .and_then(|p| p.parent().map(|d| d.to_path_buf()))
                .unwrap_or_else(|| PathBuf::from("."))
        })
        .clone()
}

pub fn config_path() -> PathBuf {
    data_dir().join("config.ini")
}

pub fn db_path() -> PathBuf {
    data_dir().join("competition.db")
}

fn defaults() -> Values {
    DEFAULTS
        .iter()
        .map(|(s, k, v)| ((s.to_string(), k.to_string()), v.to_string()))
        .collect()
}

/// Lit un fichier INI simple ; commentaires « ; » ou « # », y compris en fin de ligne.
pub fn parse_ini(text: &str) -> Values {
    let mut out = Values::new();
    let mut section = String::new();
    for raw in text.lines() {
        let line = raw.trim();
        if line.is_empty() || line.starts_with(';') || line.starts_with('#') {
            continue;
        }
        if line.starts_with('[') && line.ends_with(']') {
            section = line[1..line.len() - 1].trim().to_string();
            continue;
        }
        if let Some((k, v)) = line.split_once('=') {
            let mut value = v.to_string();
            for marker in [" ;", " #", "\t;", "\t#"] {
                if let Some(pos) = value.find(marker) {
                    value.truncate(pos);
                }
            }
            out.insert((section.clone(), k.trim().to_string()), value.trim().to_string());
        }
    }
    out
}

pub fn render(values: &Values) -> String {
    let mut text = TEMPLATE.to_string();
    for ((s, k), v) in values {
        text = text.replace(&format!("{{{s}.{k}}}"), v);
    }
    text
}

fn store() -> &'static RwLock<Values> {
    VALUES.get_or_init(|| RwLock::new(defaults()))
}

/// Lit config.ini (le crée avec les valeurs par défaut s'il n'existe pas).
pub fn load() {
    let mut values = defaults();
    match std::fs::read_to_string(config_path()) {
        Ok(text) => {
            for (key, value) in parse_ini(&text) {
                if values.contains_key(&key) {
                    values.insert(key, value);
                }
            }
        }
        Err(_) => {
            let _ = std::fs::write(config_path(), render(&values));
        }
    }
    *store().write().unwrap() = values;
}

/// Enregistre des réglages (section, clé, valeur) et réécrit config.ini.
pub fn save(updates: &[(&str, &str, String)]) -> std::io::Result<()> {
    let mut values = store().write().unwrap();
    for (s, k, v) in updates {
        let key = (s.to_string(), k.to_string());
        if values.contains_key(&key) {
            values.insert(key, v.trim().to_string());
        }
    }
    std::fs::write(config_path(), render(&values))
}

pub fn get(section: &str, key: &str) -> String {
    store()
        .read()
        .unwrap()
        .get(&(section.to_string(), key.to_string()))
        .cloned()
        .unwrap_or_default()
}

pub fn get_f64(section: &str, key: &str, default: f64) -> f64 {
    get(section, key).replace(',', ".").parse().unwrap_or(default)
}

pub fn get_i64(section: &str, key: &str, default: i64) -> i64 {
    get(section, key).parse().unwrap_or(default)
}

pub fn get_bool(section: &str, key: &str) -> bool {
    matches!(get(section, key).to_lowercase().as_str(), "oui" | "yes" | "true" | "1")
}

/// Zone analysée (x, y, largeur, hauteur) ou None.
pub fn get_zone() -> Option<[i64; 4]> {
    let parts: Vec<i64> = get("camera", "zone")
        .split(',')
        .filter_map(|v| v.trim().parse().ok())
        .collect();
    (parts.len() == 4 && parts[2] > 0 && parts[3] > 0).then(|| [parts[0], parts[1], parts[2], parts[3]])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_python_style_ini() {
        let v = parse_ini("[serveur]\nport = 5050 ; commentaire\n# x\n[camera]\nzone = 1,2,3,4\n");
        assert_eq!(v[&("serveur".into(), "port".into())], "5050");
        assert_eq!(v[&("camera".into(), "zone".into())], "1,2,3,4");
    }

    #[test]
    fn render_then_parse_roundtrip() {
        let d = defaults();
        let back = parse_ini(&render(&d));
        for (k, v) in &d {
            assert_eq!(back.get(k), Some(v), "{k:?}");
        }
    }
}
