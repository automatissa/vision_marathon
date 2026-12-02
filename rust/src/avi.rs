//! Vidéos AVI au format MJPG écrites directement à partir des images JPEG de
//! la caméra : aucun décodage / ré-encodage (rapide, aucune perte de qualité).
//! Lisibles par VLC, le lecteur Windows et OpenCV (version Python).

use std::io::{self, Write};

fn le32(v: u32) -> [u8; 4] {
    v.to_le_bytes()
}

fn chunk(id: &[u8; 4], data: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(8 + data.len() + 1);
    out.extend_from_slice(id);
    out.extend_from_slice(&le32(data.len() as u32));
    out.extend_from_slice(data);
    if data.len() % 2 == 1 {
        out.push(0); // alignement sur 2 octets
    }
    out
}

fn list(kind: &[u8; 4], content: &[u8]) -> Vec<u8> {
    let mut data = Vec::with_capacity(4 + content.len());
    data.extend_from_slice(kind);
    data.extend_from_slice(content);
    chunk(b"LIST", &data)
}

/// Écrit une vidéo AVI MJPG à partir d'images JPEG de même taille.
pub fn write<W: Write>(out: &mut W, frames: &[&[u8]], width: u32, height: u32, fps: f64) -> io::Result<()> {
    let fps = if fps.is_finite() && fps > 0.0 { fps } else { 15.0 };
    // cadence en fraction rate/scale (précision au millième)
    let (rate, scale) = ((fps * 1000.0).round() as u32, 1000u32);
    let us_per_frame = (1_000_000.0 / fps).round() as u32;
    let n = frames.len() as u32;
    let max_frame = frames.iter().map(|f| f.len()).max().unwrap_or(0) as u32;

    let mut avih = Vec::new();
    for v in [us_per_frame, max_frame * (fps.ceil() as u32), 0, 0x10 /* AVIF_HASINDEX */, n, 0, 1,
              max_frame, width, height, 0, 0, 0, 0] {
        avih.extend_from_slice(&le32(v));
    }
    let mut strh = Vec::new();
    strh.extend_from_slice(b"vids");
    strh.extend_from_slice(b"MJPG");
    for v in [0u32, 0, 0, scale, rate, 0, n, max_frame, u32::MAX, 0] {
        strh.extend_from_slice(&le32(v));
    }
    strh.extend_from_slice(&[0u8; 8]); // rcFrame
    let mut strf = Vec::new(); // BITMAPINFOHEADER
    for v in [40u32, width, height] {
        strf.extend_from_slice(&le32(v));
    }
    strf.extend_from_slice(&1u16.to_le_bytes());
    strf.extend_from_slice(&24u16.to_le_bytes());
    strf.extend_from_slice(b"MJPG");
    for v in [width * height * 3, 0, 0, 0, 0] {
        strf.extend_from_slice(&le32(v));
    }
    let strl = list(b"strl", &[chunk(b"strh", &strh), chunk(b"strf", &strf)].concat());
    let hdrl = list(b"hdrl", &[chunk(b"avih", &avih), strl].concat());

    let mut movi_content = Vec::new();
    let mut idx1 = Vec::new();
    for frame in frames {
        let offset = 4 + movi_content.len() as u32; // depuis « movi »
        idx1.extend_from_slice(b"00dc");
        idx1.extend_from_slice(&le32(0x10)); // AVIIF_KEYFRAME
        idx1.extend_from_slice(&le32(offset));
        idx1.extend_from_slice(&le32(frame.len() as u32));
        movi_content.extend_from_slice(&chunk(b"00dc", frame));
    }
    let movi = list(b"movi", &movi_content);
    let body = [b"AVI ".to_vec(), hdrl, movi, chunk(b"idx1", &idx1)].concat();
    out.write_all(b"RIFF")?;
    out.write_all(&le32(body.len() as u32))?;
    out.write_all(&body)
}

/// Relit les images JPEG et la cadence d'une vidéo AVI MJPG (pour la lecture dans l'application).
pub fn read(data: &[u8]) -> Option<(Vec<&[u8]>, f64)> {
    if data.len() < 12 || &data[0..4] != b"RIFF" || &data[8..12] != b"AVI " {
        return None;
    }
    let mut frames = Vec::new();
    let mut fps = 15.0;
    let mut stack = vec![(12usize, data.len())];
    while let Some((mut pos, end)) = stack.pop() {
        while pos + 8 <= end {
            let id = &data[pos..pos + 4];
            let len = u32::from_le_bytes(data[pos + 4..pos + 8].try_into().ok()?) as usize;
            let body = pos + 8;
            let stop = (body + len).min(end);
            if id == b"LIST" && stop >= body + 4 {
                stack.push((body + 4, stop)); // contenu de la liste
            } else if id == b"strh" && len >= 28 {
                let scale = u32::from_le_bytes(data[body + 20..body + 24].try_into().ok()?);
                let rate = u32::from_le_bytes(data[body + 24..body + 28].try_into().ok()?);
                if scale > 0 && rate > 0 {
                    fps = rate as f64 / scale as f64;
                }
            } else if &id[2..4] == b"dc" || &id[2..4] == b"db" {
                frames.push(&data[body..stop]);
            }
            pos = body + len + (len % 2);
        }
    }
    Some((frames, fps))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn write_then_read() {
        let a = crate::jpeg::encode_rgb(32, 24, &vec![10u8; 32 * 24 * 3], 80).unwrap();
        let b = crate::jpeg::encode_rgb(32, 24, &vec![200u8; 32 * 24 * 3], 80).unwrap();
        let mut file = Vec::new();
        write(&mut file, &[&a, &b, &a], 32, 24, 14.7).unwrap();
        let (frames, fps) = read(&file).unwrap();
        assert_eq!(frames.len(), 3);
        assert_eq!(frames[1], &b[..]);
        assert!((fps - 14.7).abs() < 0.01);
    }
}

#[cfg(test)]
mod interop {
    /// Écrit une vidéo dans le dossier temporaire pour la relire avec OpenCV (test externe).
    #[test]
    fn dump_for_opencv() {
        let frames: Vec<Vec<u8>> = (0..30u8).map(|i| {
            let rgb: Vec<u8> = (0..160 * 120).flat_map(|p| [i * 8, (p % 160) as u8, 100]).collect();
            crate::jpeg::encode_rgb(160, 120, &rgb, 85).unwrap()
        }).collect();
        let refs: Vec<&[u8]> = frames.iter().map(|f| f.as_slice()).collect();
        let mut out = std::fs::File::create(std::env::temp_dir().join("vm_rust_test.avi")).unwrap();
        super::write(&mut out, &refs, 160, 120, 15.0).unwrap();
    }
}
