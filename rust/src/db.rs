//! Base SQLite : même schéma que la version Python (competition.db compatible).

use rusqlite::{params, Connection, OptionalExtension};
use serde::Serialize;
use std::collections::HashMap;

pub fn open() -> rusqlite::Result<Connection> {
    let db = Connection::open(crate::config::db_path())?;
    db.busy_timeout(std::time::Duration::from_secs(5))?;
    db.execute_batch(
        "PRAGMA journal_mode=WAL;
         CREATE TABLE IF NOT EXISTS participants (epc TEXT PRIMARY KEY, name TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS passages (
            id INTEGER PRIMARY KEY AUTOINCREMENT, epc TEXT NOT NULL,
            lap INTEGER NOT NULL, lap_seconds REAL NOT NULL,
            elapsed_seconds REAL NOT NULL, timestamp TEXT NOT NULL);
         CREATE TABLE IF NOT EXISTS medias (
            id INTEGER PRIMARY KEY AUTOINCREMENT, epc TEXT, name TEXT, bib TEXT, lap INTEGER,
            passage_id INTEGER, kind TEXT NOT NULL, photo TEXT, video TEXT,
            duration REAL, created TEXT NOT NULL);",
    )?;
    let has = |table: &str, col: &str| -> rusqlite::Result<bool> {
        let mut st = db.prepare(&format!("PRAGMA table_info({table})"))?;
        let names: Vec<String> = st.query_map([], |r| r.get(1))?.collect::<Result<_, _>>()?;
        Ok(names.iter().any(|n| n == col))
    };
    if !has("participants", "bib")? {
        db.execute("ALTER TABLE participants ADD COLUMN bib TEXT", [])?;
    }
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_participants_bib ON participants(bib)", [])?;
    if !has("passages", "source")? {
        db.execute("ALTER TABLE passages ADD COLUMN source TEXT NOT NULL DEFAULT 'rfid'", [])?;
    }
    Ok(db)
}

pub fn now_iso() -> String {
    chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string()
}

#[derive(Serialize, Clone, Debug)]
pub struct Row {
    pub epc: String,
    pub name: String,
    pub bib: Option<String>,
    pub laps: i64,
    pub last_lap: Option<f64>,
    pub best_lap: Option<f64>,
    pub last_elapsed: Option<f64>,
    pub last_source: Option<String>,
    pub sources: HashMap<String, i64>,
}

pub struct Passage {
    pub lap: i64,
    pub lap_seconds: f64,
    pub elapsed: f64,
    pub timestamp: String,
    pub source: String,
}

/// Classement : plus de tours d'abord, puis le premier arrivé à ce nombre de tours.
pub fn ranking(db: &Connection) -> rusqlite::Result<(Vec<Row>, HashMap<String, Vec<Passage>>)> {
    let mut by_epc: HashMap<String, Vec<Passage>> = HashMap::new();
    let mut st = db.prepare(
        "SELECT epc, lap, lap_seconds, elapsed_seconds, timestamp, source FROM passages ORDER BY id",
    )?;
    let mut q = st.query([])?;
    while let Some(r) = q.next()? {
        by_epc.entry(r.get(0)?).or_default().push(Passage {
            lap: r.get(1)?, lap_seconds: r.get(2)?, elapsed: r.get(3)?, timestamp: r.get(4)?, source: r.get(5)?,
        });
    }
    let mut rows = vec![];
    let mut st = db.prepare("SELECT epc, name, bib FROM participants ORDER BY name")?;
    let mut q = st.query([])?;
    while let Some(r) = q.next()? {
        let epc: String = r.get(0)?;
        let ps = by_epc.get(&epc);
        let empty = vec![];
        let ps = ps.unwrap_or(&empty);
        let mut sources = HashMap::new();
        for s in ["rfid", "camera", "both"] {
            sources.insert(s.to_string(), ps.iter().filter(|p| p.source == s).count() as i64);
        }
        rows.push(Row {
            name: r.get(1)?, bib: r.get(2)?, laps: ps.len() as i64,
            last_lap: ps.last().map(|p| p.lap_seconds),
            best_lap: ps.iter().map(|p| p.lap_seconds).reduce(f64::min),
            last_elapsed: ps.last().map(|p| p.elapsed),
            last_source: ps.last().map(|p| p.source.clone()),
            sources, epc,
        });
    }
    rows.sort_by(|a, b| b.laps.cmp(&a.laps).then(
        a.last_elapsed.unwrap_or(f64::INFINITY).total_cmp(&b.last_elapsed.unwrap_or(f64::INFINITY))));
    Ok((rows, by_epc))
}

pub fn insert_passage(db: &Connection, epc: &str, lap: i64, lap_s: f64, elapsed: f64, source: &str) -> rusqlite::Result<i64> {
    db.execute(
        "INSERT INTO passages (epc, lap, lap_seconds, elapsed_seconds, timestamp, source) VALUES (?1,?2,?3,?4,?5,?6)",
        params![epc, lap, lap_s, elapsed, now_iso(), source],
    )?;
    Ok(db.last_insert_rowid())
}

pub fn participant(db: &Connection, epc: &str) -> rusqlite::Result<Option<(String, Option<String>)>> {
    db.query_row("SELECT name, bib FROM participants WHERE epc=?1", [epc], |r| Ok((r.get(0)?, r.get(1)?)))
        .optional()
}

pub fn fmt_time(seconds: Option<f64>) -> String {
    let Some(s) = seconds else { return String::new() };
    let h = (s / 3600.0).floor();
    let m = ((s - h * 3600.0) / 60.0).floor();
    format!("{:02}:{:02}:{:05.2}", h as i64, m as i64, s - h * 3600.0 - m * 60.0)
}

/// Normalise un numéro de dossard : « 0042 » -> « 42 ». None si invalide.
pub fn normalize_bib(value: &str) -> Option<String> {
    let t: String = value.chars().filter(|c| !c.is_whitespace()).collect();
    if t.is_empty() || t.len() > 5 || !t.chars().all(|c| c.is_ascii_digit()) {
        return None;
    }
    Some(t.parse::<u64>().ok()?.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn helpers() {
        assert_eq!(normalize_bib(" 0042 "), Some("42".into()));
        assert_eq!(normalize_bib("123456"), None);
        assert_eq!(normalize_bib("4a"), None);
        assert_eq!(fmt_time(Some(45.0)), "00:00:45.00");
        assert_eq!(fmt_time(Some(3725.5)), "01:02:05.50");
    }
}
