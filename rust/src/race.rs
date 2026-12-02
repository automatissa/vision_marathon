//! Comptage des tours : mêmes règles que la version Python.
//!
//! - chaque système (RFID, caméra) a sa propre détection d'absence ;
//! - un participant ne peut pas faire deux tours en moins de « tour_minimum » ;
//! - un passage vu par les deux systèmes à moins de 5 s d'écart compte une
//!   seule fois (source « both ») ;
//! - option : passages ignorés juste après le départ (départ sur la ligne).

use std::collections::{HashMap, HashSet};

pub const MERGE_SECONDS: f64 = 5.0;

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
#[allow(dead_code)] // Camera : lecture des dossards, étape 2 de la version Rust
pub enum Source {
    Rfid,
    Camera,
}

impl Source {
    pub fn as_str(self) -> &'static str {
        match self {
            Source::Rfid => "rfid",
            Source::Camera => "camera",
        }
    }
}

#[derive(Clone, Copy, Debug)]
pub struct Rules {
    pub min_lap: f64,
    pub absence: f64,
    pub ignore_start: f64,
}

/// Résultat d'une détection.
#[derive(Debug, PartialEq)]
pub enum Outcome {
    /// Rien à faire (pas armé, trop tôt, course arrêtée...).
    Ignored,
    /// Nouveau tour à enregistrer.
    Lap { lap: i64, lap_seconds: f64, elapsed: f64 },
    /// Le dernier tour (id en base) a aussi été vu par l'autre système.
    SeenByBoth { passage_id: i64 },
}

#[derive(Default)]
pub struct Race {
    pub running: bool,
    pub started: f64,
    pub stopped_elapsed: f64,
    pub known: HashSet<String>,
    #[allow(dead_code)] // étape 2 : dossard lu -> participant
    pub bib_to_epc: HashMap<String, String>,
    last_seen: HashMap<(Source, String), f64>,
    armed: HashMap<(Source, String), bool>,
    last_lap: HashMap<String, f64>,
    laps: HashMap<String, i64>,
    last_passage: HashMap<String, (i64, &'static str)>,
}

impl Race {
    pub fn start(&mut self, now: f64, known: HashSet<String>, bib_to_epc: HashMap<String, String>) {
        *self = Race { running: true, started: now, known, bib_to_epc, ..Default::default() };
    }

    pub fn stop(&mut self, now: f64) {
        if self.running {
            self.stopped_elapsed = now - self.started;
            self.running = false;
        }
    }

    pub fn elapsed(&self, now: f64) -> f64 {
        if self.running { now - self.started } else { self.stopped_elapsed }
    }

    /// Une absence assez longue réarme la détection (appelé régulièrement).
    pub fn rearm_absent(&mut self, now: f64, absence: f64) {
        for (key, seen) in &self.last_seen {
            if now - seen >= absence {
                self.armed.insert(key.clone(), true);
            }
        }
    }

    pub fn detect(&mut self, epc: &str, source: Source, now: f64, rules: Rules) -> Outcome {
        if !self.running || now < self.started {
            return Outcome::Ignored;
        }
        let key = (source, epc.to_string());
        if let Some(prev) = self.last_seen.get(&key) {
            if now - prev >= rules.absence {
                self.armed.insert(key.clone(), true);
            }
        }
        self.last_seen.insert(key.clone(), now);
        if !*self.armed.get(&key).unwrap_or(&true) {
            return Outcome::Ignored;
        }
        if now - self.started < rules.ignore_start {
            // Départ sur la ligne : il faudra quitter l'antenne / la caméra puis revenir.
            self.armed.insert(key, false);
            return Outcome::Ignored;
        }
        let lap_seconds = match self.last_lap.get(epc) {
            None => now - self.started, // premier passage accepté tout de suite
            Some(last) => {
                let lap_seconds = now - last;
                if lap_seconds < rules.min_lap {
                    return self.seen_by_both(epc, source, now);
                }
                lap_seconds
            }
        };
        let lap = self.laps.get(epc).copied().unwrap_or(0) + 1;
        Outcome::Lap { lap, lap_seconds, elapsed: now - self.started }
    }

    /// À appeler après l'enregistrement en base d'un tour accepté.
    pub fn confirm_lap(&mut self, epc: &str, source: Source, now: f64, lap: i64, passage_id: i64) {
        self.laps.insert(epc.to_string(), lap);
        self.last_lap.insert(epc.to_string(), now);
        self.last_passage.insert(epc.to_string(), (passage_id, source.as_str()));
        self.armed.insert((source, epc.to_string()), false);
    }

    fn seen_by_both(&mut self, epc: &str, source: Source, now: f64) -> Outcome {
        let Some((id, src)) = self.last_passage.get(epc).copied() else { return Outcome::Ignored };
        let last = self.last_lap[epc];
        if src == source.as_str() || src == "both" || (now - last).abs() > MERGE_SECONDS {
            return Outcome::Ignored;
        }
        self.last_passage.insert(epc.to_string(), (id, "both"));
        Outcome::SeenByBoth { passage_id: id }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const R: Rules = Rules { min_lap: 10.0, absence: 2.0, ignore_start: 0.0 };

    fn race() -> Race {
        let mut r = Race::default();
        let known = ["E1", "E2", "E3"].iter().map(|s| s.to_string()).collect();
        r.start(100.0, known, HashMap::new());
        r
    }

    /// Simule l'application : enregistre les tours acceptés, renvoie (epc, tour, temps, source).
    fn run(r: &mut Race, events: &[(&str, Source, f64)], rules: Rules) -> Vec<(String, i64, f64, &'static str)> {
        let mut rows: Vec<(String, i64, f64, &'static str)> = vec![];
        for (epc, src, t) in events {
            match r.detect(epc, *src, *t, rules) {
                Outcome::Lap { lap, lap_seconds, .. } => {
                    rows.push((epc.to_string(), lap, (lap_seconds * 10.0).round() / 10.0, src.as_str()));
                    r.confirm_lap(epc, *src, *t, lap, rows.len() as i64);
                }
                Outcome::SeenByBoth { passage_id } => rows[(passage_id - 1) as usize].3 = "both",
                Outcome::Ignored => {}
            }
        }
        rows
    }

    #[test]
    fn same_scenario_as_python_tests() {
        use Source::*;
        let mut r = race();
        let rows = run(&mut r, &[
            ("E1", Rfid, 130.0), ("E1", Camera, 130.8),   // même passage -> both
            ("E2", Camera, 131.0), ("E2", Rfid, 131.5),   // caméra d'abord -> both
            ("E3", Camera, 132.0),                        // caméra seule
            ("E1", Rfid, 131.0),                          // encore sous l'antenne
            ("E1", Rfid, 170.0), ("E1", Camera, 170.2),   // tour 2 -> both
            ("E3", Rfid, 180.0),                          // tour 2 RFID seul
        ], R);
        let expect = vec![
            ("E1".to_string(), 1, 30.0, "both"), ("E2".to_string(), 1, 31.0, "both"),
            ("E3".to_string(), 1, 32.0, "camera"), ("E1".to_string(), 2, 40.0, "both"),
            ("E3".to_string(), 2, 48.0, "rfid"),
        ];
        assert_eq!(rows, expect);
    }

    #[test]
    fn continuous_presence_counts_once() {
        let mut r = race();
        let events: Vec<_> = (0..100).map(|i| ("E1", Source::Rfid, 110.0 + i as f64 * 0.1)).collect();
        assert_eq!(run(&mut r, &events, R).len(), 1);
    }

    #[test]
    fn ignore_start_window() {
        let rules = Rules { ignore_start: 30.0, ..R };
        let mut r = race();
        let mut events: Vec<_> = (0..80).map(|i| ("E1", Source::Rfid, 101.0 + i as f64 * 0.5)).collect();
        events.push(("E2", Source::Rfid, 102.0));
        events.push(("E2", Source::Rfid, 145.0));
        let rows = run(&mut r, &events, rules);
        assert_eq!(rows, vec![("E2".to_string(), 1, 45.0, "rfid")]);
    }

    #[test]
    fn stopped_race_ignores() {
        let mut r = race();
        r.stop(150.0);
        assert_eq!(r.detect("E1", Source::Rfid, 160.0, R), Outcome::Ignored);
        assert_eq!(r.elapsed(999.0), 50.0);
    }
}
