//! The host can recover the complete LF-terminated prefix after a process failure.
use super::compare;
use serde::Serialize;
use serde_json::{Value, json};
use std::{fs::File, io::Write, path::Path};

const MAX_LINE: usize = 16_384;
const MAX_STEPS: usize = 200;

#[derive(Serialize)]
struct Record<'a> {
    schema: u8,
    run: &'a str,
    partial: bool,
    i: usize,
    action: &'a str,
    step_ok: bool,
    frames: usize,
    simulation_tick: u64,
    // Held after this step. The step before it has what a picture started with.
    #[serde(skip_serializing_if = "Option::is_none")]
    memory_mb: Option<usize>,
    #[serde(skip_serializing_if = "Option::is_none")]
    value: Option<&'a Value>,
    #[serde(skip_serializing_if = "Option::is_none")]
    value_omitted: Option<bool>,
}

fn encode(line: &mut [u8], mut record: Record<'_>) -> Option<usize> {
    for _ in 0..2 {
        let mut buffer = &mut line[..MAX_LINE - 1];
        if serde_json::to_writer(&mut buffer, &record).is_ok() {
            let end = MAX_LINE - 1 - buffer.len();
            line[end] = b'\n';
            return Some(end + 1);
        }
        record.value = None;
        record.value_omitted = Some(true);
    }
    None
}

pub(super) struct Journal {
    file: Option<File>,
    run: String,
    count: usize,
    buffer: Vec<u8>,
}

impl Journal {
    pub(super) fn open(dir: &Path) -> Option<Self> {
        if !dir.parent()?.ends_with(".studio-workflow/captures") {
            return None;
        }
        let run = compare::run_id(dir)?.to_owned();
        Some(Self {
            file: compare::create_journal(dir).ok(), run, count: 0, buffer: vec![0; MAX_LINE],
        })
    }

    pub(super) fn record(&mut self, i: usize, action: &str, step_ok: bool, frames: usize, tick: u64, value: Option<&Value>) {
        let Some(mut file) = self.file.take() else { return };
        if i != self.count + 1 || i > MAX_STEPS {
            return;
        }
        let record = Record {
            schema: 1, run: &self.run, partial: true, i, action, step_ok,
            frames, simulation_tick: tick, memory_mb: Some(crate::play_serve::held_mb()[0]).filter(|&mb| mb > 0),
            value, value_omitted: None,
        };
        let Some(len) = encode(&mut self.buffer, record) else { return };
        if file.write_all(&self.buffer[..len]).and_then(|_| file.flush()).is_ok() {
            self.count = i;
            self.file = Some(file);
        }
    }

    pub(super) fn status(&self) -> Value {
        json!({"schema":1,"steps_written":self.count,"write_failed":self.file.is_none()})
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn records_are_bounded_and_never_assert_overall_success() {
        let mut bytes = vec![0; MAX_LINE];
        for (value, omitted) in [(json!("a\nb"), false), (json!("x".repeat(MAX_LINE)), true)] {
            let len = encode(&mut bytes, Record {
                schema:1, run:"run-xxxxxxxx", partial:true, i:1, action:"run", step_ok:true,
                frames:0, simulation_tick:30, memory_mb:Some(512), value:Some(&value), value_omitted:None,
            }).unwrap();
            assert_eq!(bytes[len-1], b'\n');
            assert!(!bytes[..len-1].contains(&b'\n'));
            let line: Value = serde_json::from_slice(&bytes[..len]).unwrap();
            assert!(line.get("ok").is_none());
            assert_eq!(line["partial"], true);
            assert_eq!(line.get("value_omitted").is_some(), omitted);
            if omitted {
                assert!(line.get("value").is_none());
            } else {
                assert_eq!(line["value"], value);
            }
        }
    }
}
