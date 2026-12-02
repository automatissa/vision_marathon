//! Lecteur RFID UHF (R200) : détection du port USB, lecture des trames.

use std::io::{Read, Write};
use std::time::{Duration, Instant};

pub const BAUDRATE: u32 = 115_200;
pub const COMMAND: [u8; 7] = [0xAA, 0x00, 0x22, 0x00, 0x00, 0x22, 0xDD];
pub const POLL: Duration = Duration::from_millis(100);

/// Puces USB-série courantes des lecteurs RFID (VID, PID) : CH340, CH9102,
/// CP2102, FTDI FT232R / FT231X, PL2303.
pub const USB_SERIAL_IDS: &[(u16, u16)] = &[
    (0x1A86, 0x7523), (0x1A86, 0x55D4), (0x10C4, 0xEA60),
    (0x0403, 0x6001), (0x0403, 0x6015), (0x067B, 0x2303),
];

#[derive(Clone, Debug, serde::Serialize)]
pub struct PortInfo {
    pub device: String,
    pub description: String,
    pub vid_pid: Option<(u16, u16)>,
}

impl PortInfo {
    pub fn is_known_reader(&self) -> bool {
        self.vid_pid.map_or(false, |id| USB_SERIAL_IDS.contains(&id))
    }
}

/// Lit VID/PID d'un port série USB sous Linux dans /sys (sans libudev).
#[cfg(target_os = "linux")]
fn linux_usb_ids(device: &str) -> Option<(u16, u16, String)> {
    let name = std::path::Path::new(device).file_name()?.to_str()?.to_string();
    let mut dir = std::fs::canonicalize(format!("/sys/class/tty/{name}/device")).ok()?;
    for _ in 0..6 {
        let vid = std::fs::read_to_string(dir.join("idVendor"));
        let pid = std::fs::read_to_string(dir.join("idProduct"));
        if let (Ok(v), Ok(p)) = (vid, pid) {
            let product = std::fs::read_to_string(dir.join("product")).unwrap_or_default();
            return Some((
                u16::from_str_radix(v.trim(), 16).ok()?,
                u16::from_str_radix(p.trim(), 16).ok()?,
                product.trim().to_string(),
            ));
        }
        dir = dir.parent()?.to_path_buf();
    }
    None
}

pub fn list_ports() -> Vec<PortInfo> {
    let mut out = vec![];
    for p in serialport::available_ports().unwrap_or_default() {
        let mut info = PortInfo { device: p.port_name.clone(), description: String::new(), vid_pid: None };
        if let serialport::SerialPortType::UsbPort(usb) = &p.port_type {
            info.vid_pid = Some((usb.vid, usb.pid));
            info.description = usb.product.clone().unwrap_or_default();
        }
        #[cfg(target_os = "linux")]
        if info.vid_pid.is_none() {
            if let Some((v, pid, product)) = linux_usb_ids(&p.port_name) {
                info.vid_pid = Some((v, pid));
                info.description = product;
            }
        }
        out.push(info);
    }
    out.sort_by(|a, b| a.device.cmp(&b.device));
    out
}

/// Port du lecteur : réglage, sinon puce connue, sinon n'importe quel port USB.
pub fn find_port(setting: &str) -> Option<String> {
    if !setting.is_empty() && !setting.eq_ignore_ascii_case("auto") {
        return Some(setting.to_string());
    }
    let ports = list_ports();
    ports.iter().find(|p| p.is_known_reader())
        .or_else(|| ports.iter().find(|p| p.vid_pid.is_some()))
        .map(|p| p.device.clone())
}

/// Extrait les trames complètes du tampon (AA ... checksum DD).
pub fn decode_frames(buf: &mut Vec<u8>) -> Vec<Vec<u8>> {
    let mut frames = vec![];
    loop {
        let Some(start) = buf.iter().position(|&b| b == 0xAA) else {
            buf.clear();
            return frames;
        };
        buf.drain(..start);
        if buf.len() < 7 {
            return frames;
        }
        let n = u16::from_be_bytes([buf[3], buf[4]]) as usize;
        if n > 512 {
            buf.remove(0);
            continue;
        }
        let size = n + 7;
        if buf.len() < size {
            return frames;
        }
        let frame = &buf[..size];
        let sum = frame[1..size - 2].iter().fold(0u8, |a, &b| a.wrapping_add(b));
        if frame[size - 1] != 0xDD || sum != frame[size - 2] {
            buf.remove(0);
            continue;
        }
        frames.push(frame.to_vec());
        buf.drain(..size);
    }
}

/// EPC d'une trame de notification d'inventaire (type 02, commande 22).
pub fn epc_from_frame(frame: &[u8]) -> Option<String> {
    if frame.len() < 8 || frame[1] != 0x02 || frame[2] != 0x22 {
        return None;
    }
    let payload = &frame[5..frame.len() - 2];
    if payload.len() < 5 {
        return None;
    }
    let pc = u16::from_be_bytes([payload[1], payload[2]]);
    let length = (((pc >> 11) & 0x1F) * 2) as usize;
    if length < 2 || payload.len() < 3 + length {
        return None;
    }
    Some(payload[3..3 + length].iter().map(|b| format!("{b:02X}")).collect())
}

/// Boucle de lecture : appelle `on_epc` pour chaque badge lu.
/// `status` reçoit l'état à afficher ; `should_reopen` force la réouverture (réglage changé).
pub fn run(
    port_setting: impl Fn() -> String,
    mut on_epc: impl FnMut(String, Instant),
    mut status: impl FnMut(String),
    should_reopen: impl Fn() -> bool,
    mut tick: impl FnMut(),
) {
    loop {
        let Some(port) = find_port(&port_setting()) else {
            status("Non trouvé : branche le lecteur RFID en USB".into());
            wait(Duration::from_secs(2), &should_reopen);
            continue;
        };
        let opened = serialport::new(&port, BAUDRATE).timeout(Duration::from_millis(20)).open();
        let mut reader = match opened {
            Ok(r) => r,
            Err(e) => {
                status(format!("Déconnecté ({port}) : {e}"));
                wait(Duration::from_secs(2), &should_reopen);
                continue;
            }
        };
        status(format!("Connecté ({port})"));
        let mut buf = Vec::with_capacity(1024);
        let mut chunk = [0u8; 512];
        'read: while !should_reopen() {
            tick();
            if let Err(e) = reader.write_all(&COMMAND).and_then(|_| reader.flush()) {
                status(format!("Déconnecté ({port}) : {e}"));
                break 'read;
            }
            let until = Instant::now() + POLL;
            while Instant::now() < until {
                match reader.read(&mut chunk) {
                    Ok(0) => {}
                    Ok(n) => {
                        buf.extend_from_slice(&chunk[..n]);
                        for frame in decode_frames(&mut buf) {
                            if let Some(epc) = epc_from_frame(&frame) {
                                on_epc(epc, Instant::now());
                            }
                        }
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::TimedOut => {}
                    Err(e) => {
                        status(format!("Déconnecté ({port}) : {e}"));
                        break 'read;
                    }
                }
            }
        }
        drop(reader);
        wait(Duration::from_secs(2), &should_reopen);
    }
}

fn wait(d: Duration, interrupt: &impl Fn() -> bool) {
    let end = Instant::now() + d;
    while Instant::now() < end && !interrupt() {
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(epc: &[u8]) -> Vec<u8> {
        // AA 02 22 PL(2) RSSI PC(2) EPC CRC(2) checksum DD
        let pc: u16 = ((epc.len() / 2) as u16) << 11;
        let mut params = vec![0xC5];
        params.extend_from_slice(&pc.to_be_bytes());
        params.extend_from_slice(epc);
        params.extend_from_slice(&[0x12, 0x34]);
        let mut f = vec![0xAA, 0x02, 0x22];
        f.extend_from_slice(&(params.len() as u16).to_be_bytes());
        f.extend_from_slice(&params);
        let sum = f[1..].iter().fold(0u8, |a, &b| a.wrapping_add(b));
        f.push(sum);
        f.push(0xDD);
        f
    }

    #[test]
    fn decodes_split_and_noisy_stream() {
        let epc = [0xE2, 0x00, 0x00, 0x17, 0x22, 0x0A, 0x01, 0x23, 0x45, 0x67, 0x89, 0xAB];
        let f = frame(&epc);
        let mut stream = vec![0x00, 0xAA, 0x13]; // bruit
        stream.extend_from_slice(&f[..5]);
        let mut buf = stream.clone();
        assert!(decode_frames(&mut buf).is_empty()); // trame incomplète
        buf.extend_from_slice(&f[5..]);
        buf.extend_from_slice(&f);
        let frames = decode_frames(&mut buf);
        assert_eq!(frames.len(), 2);
        assert_eq!(epc_from_frame(&frames[0]).unwrap(), "E2000017220A0123456789AB");
    }

    #[test]
    fn rejects_bad_checksum() {
        let mut f = frame(&[1, 2, 3, 4]);
        let n = f.len();
        f[n - 2] ^= 0xFF;
        assert!(decode_frames(&mut f).is_empty());
    }
}
