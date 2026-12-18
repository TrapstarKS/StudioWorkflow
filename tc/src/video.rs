//! Video deadlines are measured on the paused engine's 60 Hz clock.
use super::{Action, Step};
use serde_json::{Value, json};
use std::io::{self, Write};

pub(super) const HZ: u32 = 60;
const MAX_FRAMES: u32 = 1800;
const MAX_SECONDS: f64 = 30.0;
const MAX_PIXELS: u64 = 4_194_304;
const TOTAL_PIXELS: u64 = 1_500_000_000;
pub(super) const MAX_PNG_BYTES: u64 = 6 * 1024 * 1024 * 1024;

#[derive(Clone, Copy, Debug)]
pub(super) struct Schedule {
    pub fps: f64,
    pub count: u32,
    // Carry the fractional phase across adjacent video steps.
    pub offset: u32,
}

impl Schedule {
    pub fn parse(shot: &mut Value, step: &Value) -> Result<Option<Self>, String> {
        let Some(fields) = shot.as_object_mut() else { return Ok(None) };
        let enabled = match fields.remove("video") {
            None | Some(Value::Bool(false)) => false,
            Some(Value::Bool(true)) => true,
            _ => return Err("capture.video must be a boolean".into()),
        };
        let preview = match fields.remove("preview") {
            None => false,
            Some(Value::Bool(value)) if enabled => value,
            _ => return Err("capture.preview must be boolean and requires video=true".into()),
        };
        if preview && fields.get("scale").is_none_or(Value::is_null) {
            fields.insert("scale".into(), json!(0.5));
        }
        if !enabled {
            if fields.contains_key("fps") || fields.contains_key("duration") {
                return Err("capture.fps and capture.duration require video=true".into());
            }
            return Ok(None);
        }
        if fields.contains_key("compare") || step.get("optional").is_some_and(|v| v != false) {
            return Err("video requires non-optional capture steps without compare".into());
        }
        let period = step.get("every").map(|v| {
            v.as_f64().filter(|t| (1.0 / f64::from(HZ)..=10.0).contains(t))
                .ok_or("video every must be between 1/60 and 10 seconds. Remove every to use capture.fps")
        }).transpose()?;
        let fps = match fields.remove("fps") {
            Some(value) => value.as_f64().filter(|v| (0.1..=f64::from(HZ)).contains(v))
                .ok_or("capture.fps must be between 0.1 and 60")?,
            None => period.map_or(if preview { 15.0 } else { 30.0 }, |t| 1.0 / t),
        };
        if period.is_some_and(|t| (fps * t - 1.0).abs() > 1e-8) {
            return Err(format!("capture.fps={fps} conflicts with every. Remove every or set it to {}", 1.0 / fps));
        }
        let count = match (fields.remove("duration"), step.get("times")) {
            (Some(_), Some(_)) => return Err("choose capture.duration or step times, not both".into()),
            (Some(value), None) => {
                let frames = value.as_f64().filter(|s| *s > 0.0 && *s <= MAX_SECONDS)
                    .ok_or("capture.duration must be positive and at most 30 seconds")? * fps;
                if frames.round() < 1.0 || (frames - frames.round()).abs() > 1e-7 {
                    return Err("capture.duration multiplied by fps must give a whole frame count. Use times for an exact count".into());
                }
                frames.round() as u32
            }
            (None, Some(n)) => n.as_u64().filter(|v| (1..=u64::from(MAX_FRAMES)).contains(v))
                .ok_or("video times must be an integer from 1 to 1800")? as u32,
            (None, None) => 1,
        };
        Ok(Some(Self { fps, count, offset: 0 }))
    }

    fn tick(&self, index: u32) -> u64 {
        (f64::from(index) * f64::from(HZ) / self.fps).round() as u64
    }

    pub fn deadline(&self, start: u64, index: u32) -> u64 {
        start + (self.tick(self.offset + index) - self.tick(self.offset))
    }

    pub fn require_tick(&self, start: u64, index: u32, tick: u64) -> Result<(), String> {
        let expected = self.deadline(start, index);
        if tick != expected {
            return Err(format!("video sample {} expected simulation tick {expected}, got {tick}. Check yielding watches and the Play time limits", index + 1));
        }
        Ok(())
    }

    pub fn require_interval(&self, start: u64, index: u32, tick: u64, remaining: u32) -> Result<(), String> {
        self.require_tick(start, index, tick)?;
        let ticks = self.deadline(start, index + 1) - tick;
        if ticks > u64::from(remaining) {
            return Err(format!("video sample {} needs {ticks} ticks, {remaining} left. Raise the Play seconds limit or shorten the video", index + 1));
        }
        Ok(())
    }
}

// A time cap or a paced Play can shorten a batch. Only accept actual engine ticks.
pub(super) fn advance_to(
    mut tick: u64,
    target: u64,
    mut advance: impl FnMut(u32) -> Result<u64, String>,
) -> Result<(), String> {
    while tick < target {
        let batch = (target - tick).min(u64::from(HZ)) as u32;
        let next = advance(batch)?;
        if next <= tick || next - tick > u64::from(batch) {
            return Err(format!("video requested {batch} ticks at {tick}, got simulation tick {next}"));
        }
        tick = next;
    }
    if tick != target {
        return Err(format!("video missed simulation tick {target}, already at {tick}"));
    }
    Ok(())
}

#[derive(Clone, Copy, Debug)]
pub(super) struct Plan {
    pub frames: u32,
    pub fps: f64,
}

pub(super) fn plan(steps: &mut [Step], viewport: [u32; 2]) -> Result<Option<Plan>, String> {
    let Some(first) = steps.iter().find_map(|s| s.video) else {
        let frames: u32 = steps.iter().filter(|s| matches!(s.action, Action::Capture(_))).map(|s| s.times).sum();
        if frames > 100 {
            return Err("at most 100 captures per run".into());
        }
        return Ok(None);
    };
    let mut frames = 0;
    let mut ended = false;
    let mut ordinary = 0;
    let mut pixels = 0;
    for step in steps {
        let Action::Capture(shot) = &step.action else {
            ended |= frames > 0;
            continue;
        };
        if shot.compares() {
            return Err("capture.compare and video require separate runs".into());
        }
        if let Some(schedule) = &mut step.video {
            if ended {
                return Err("Keep video steps adjacent. Record separate clips for sequences with intervening actions.".into());
            }
            if (schedule.fps - first.fps).abs() > 1e-8 {
                return Err("use one capture.fps for all video steps in the recording".into());
            }
            schedule.fps = first.fps;
            schedule.offset = frames;
            frames += schedule.count;
        } else {
            ordinary += step.times;
            ended |= frames > 0;
        }
        if ordinary > 100 || ordinary + frames > MAX_FRAMES || f64::from(frames) / first.fps > MAX_SECONDS + 1e-8 {
            return Err("video permits up to 30 seconds, 1800 total frames and 100 ordinary PNG captures".into());
        }
        // The whole viewport is rendered before cropping.
        let [w, h] = shot.scaled_size(viewport)?;
        let area = u64::from(w) * u64::from(h);
        pixels += area * u64::from(step.times);
        if area > MAX_PIXELS || pixels > TOTAL_PIXELS {
            return Err("video exceeds 4194304 pixels per frame or 1500000000 pixels per run. Reduce scale, fps or duration".into());
        }
    }
    Ok(Some(Plan { frames, fps: first.fps }))
}

#[derive(Default)]
pub(super) struct Recording {
    pub count: u32,
    pub png_bytes: u64,
    pub next_tick: Option<u64>,
    pub completed: u32,
    size: Option<[u32; 2]>,
}

impl Recording {
    pub fn accept_size(&mut self, size: [u32; 2]) -> Result<(), String> {
        if self.size.is_some_and(|old| old != size) {
            return Err("video frame dimensions changed. Choose a fixed region".into());
        }
        self.size = Some(size);
        Ok(())
    }

    pub fn record(&mut self, info: &mut Value, step: usize, tick: u64) {
        self.count += 1;
        info["simulation_tick"] = json!(tick);
        info["video_index"] = json!(self.count);
        info["video_step"] = json!(step);
    }
}

pub(super) struct PngWriter<'a, W> {
    pub sink: W,
    pub used: &'a mut u64,
}

impl<W: Write> Write for PngWriter<'_, W> {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        if bytes.len() as u64 > MAX_PNG_BYTES.saturating_sub(*self.used) {
            return Err(io::Error::other("video exceeded the 6 GiB PNG budget"));
        }
        let n = self.sink.write(bytes)?;
        *self.used += n as u64;
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.sink.flush()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use super::super::Plan as PlayPlan;

    fn parse(steps: Value) -> Result<PlayPlan, String> {
        PlayPlan::parse(&json!({"capture_dir":"unused", "steps":steps}), 1)
    }

    #[test]
    fn preview_only_defaults_unspecified_video_settings() {
        for (step, fps, size) in [
            (json!({"capture":{"video":true,"preview":true,"duration":1}}), 15., [640, 360]),
            (json!({"capture":{"video":true,"preview":true,"duration":1,"scale":1,"fps":60}}), 60., [1280, 720]),
            (json!({"capture":{"video":true,"preview":true,"duration":1},"every":0.05}), 20., [640, 360]),
            (json!({"capture":{"video":true,"preview":false,"duration":1}}), 30., [1280, 720]),
        ] {
            let plan = parse(json!([step])).unwrap();
            let schedule = plan.steps[0].video.unwrap();
            assert_eq!(schedule.fps, fps);
            assert_eq!(schedule.deadline(42, schedule.count), 102);
            let Action::Capture(shot) = &plan.steps[0].action else { panic!() };
            assert_eq!(shot.scaled_size([1280, 720]).unwrap(), size);
        }
    }

    #[test]
    fn hd_video_has_exact_ticks_with_half_open_duration() {
        let plan = parse(json!([{"capture":{"video":true,"duration":21.6,"fps":60}}])).unwrap();
        assert!(!plan.edit);
        assert_eq!(plan.real, 600.);
        let schedule = plan.steps[0].video.unwrap();
        assert_eq!(schedule.count, 1296);
        assert_eq!(plan.video.unwrap().frames, 1296);
        assert_eq!(plan.steps[0].times, 1296);
        for i in 0..1296 {
            assert_eq!(schedule.deadline(30, i), 30 + u64::from(i));
        }
        assert_eq!(schedule.deadline(30, 1296), 1326);
        let explicit = parse(json!([{"capture":{"video":true,"fps":60},"times":1296}])).unwrap();
        assert_eq!(explicit.steps[0].times, 1296);
    }

    #[test]
    fn fractional_rates_stay_within_half_a_tick_and_never_repeat() {
        for fps in [23.976, 24., 29.97, 50., 59.94] {
            let count = (fps * 20.0_f64).floor() as u32;
            let plan = parse(json!([{"capture":{"video":true,"fps":fps},"times":count}])).unwrap();
            let schedule = plan.steps[0].video.unwrap();
            let start = 53;
            for i in 1..=count {
                let tick = schedule.deadline(start, i);
                assert!(tick > schedule.deadline(start, i - 1));
                assert!(((tick - start) as f64 - f64::from(i) * 60.0 / fps).abs() <= 0.500000001);
            }
        }
    }

    #[test]
    fn inferred_fps_preserves_the_requested_every_and_rejects_retiming() {
        let plan = parse(json!([{"capture":{"video":true},"every":0.12,"times":180}])).unwrap();
        let schedule = plan.steps[0].video.unwrap();
        assert!((schedule.fps - 1.0 / 0.12).abs() < 1e-9);
        assert_eq!(schedule.deadline(0, 180), 1296);
        let conflict = parse(json!([{"capture":{"video":true,"fps":60},"every":0.12,"times":180}]));
        assert!(conflict.err().unwrap().contains("Remove every"));
        assert!(parse(json!([{"capture":{"video":true,"fps":60},"every":1.0/60.0}])).is_ok());
        assert_eq!(parse(json!([{"capture":{"video":true}}])).unwrap().video.unwrap().fps, 30.);
    }

    #[test]
    fn adjacent_steps_keep_phase_and_intervening_actions_require_a_new_clip() {
        let plan = parse(json!([
            {"capture":{"video":true,"fps":24},"times":5},
            {"capture":{"video":true,"fps":24},"times":19},
        ])).unwrap();
        let a = plan.steps[0].video.unwrap();
        let b = plan.steps[1].video.unwrap();
        assert_eq!(b.offset, 5);
        for i in 0..=b.count {
            assert_eq!(b.deadline(a.deadline(30, 5), i), a.deadline(30, 5 + i));
        }
        assert_eq!(plan.video.unwrap().frames, 24);
        let clip = json!({"capture":{"video":true,"fps":24},"times":5});
        for other in [json!({"wait":1}), json!({"capture":true})] {
            assert!(parse(json!([clip, other, clip])).err().unwrap().contains("adjacent"));
        }
    }

    #[test]
    fn png_and_edit_keep_their_existing_limits() {
        let png = parse(json!([{"capture":{"focus":"Workspace.Item"},"times":100}])).unwrap();
        assert!(png.edit && png.video.is_none());
        assert_eq!(png.real, 45.);
        assert!(parse(json!([{"capture":true,"times":101}])).is_err());
        assert!(parse(json!([{"capture":true,"times":101},{"capture":{"video":true}}])).is_err());
        let mut request = json!({"steps":[{"capture":{"focus":"Workspace.Item","video":true}}],"capture_dir":"unused"});
        assert!(!PlayPlan::parse(&request, 1).unwrap().edit);
        request["mode"] = json!("edit");
        assert!(PlayPlan::parse(&request, 1).is_err());
    }

    #[test]
    fn bad_options_fail_before_play_or_gpu_initialization() {
        for step in [
            json!({"capture":{"video":1}}),
            json!({"capture":{"preview":true}}),
            json!({"capture":{"preview":false}}),
            json!({"capture":{"video":true,"preview":1}}),
            json!({"capture":{"video":true,"wait_assets":31}}),
            json!({"capture":{"fps":30}}),
            json!({"capture":{"video":false,"duration":1}}),
            json!({"capture":{"video":true,"fps":61}}),
            json!({"capture":{"video":true,"fps":0}}),
            json!({"capture":{"video":true,"duration":1},"times":30}),
            json!({"capture":{"video":true,"duration":0.05,"fps":30}}),
            json!({"capture":{"video":true,"duration":31}}),
            json!({"capture":{"video":true},"times":true}),
            json!({"capture":{"video":true},"every":0}),
            json!({"capture":{"video":true},"optional":true}),
            json!({"capture":{"video":true,"compare":{}}}),
            json!({"capture":{"video":true},"wait":1}),
        ] {
            assert!(parse(json!([step])).is_err(), "{step}");
        }
        assert!(parse(json!([{"capture":{"video":true,"fps":30}},{"capture":{"video":true,"fps":60}}])).is_err());
    }

    #[test]
    fn duration_pixels_and_frame_limits_cover_the_whole_run() {
        let small = json!({"capture":{"video":true,"scale":0.5,"fps":60},"times":1800});
        assert!(parse(json!([small])).is_ok());
        assert!(parse(json!([small,{"capture":true}])).is_err());
        assert!(parse(json!([{"capture":{"video":true,"fps":30},"times":901}])).is_err());
        assert!(parse(json!([{"capture":{"video":true,"fps":60,"scale":2},"times":500}])).is_err());
        let big = json!({"device":"4096x2048","steps":[{"capture":{"video":true,"region":[0,0,128,128]}}],
                         "capture_dir":"unused"});
        assert!(PlayPlan::parse(&big, 1).is_err());
    }

    #[test]
    fn a_cancelled_short_or_late_step_cannot_be_filled_with_duplicate_frames() {
        let schedule = Schedule { count: 60, offset: 0, fps: 60. };
        assert!(schedule.require_tick(30, 3, 32).is_err());
        assert!(schedule.require_tick(30, 3, 34).is_err());
        assert!(schedule.require_interval(30, 59, 89, 0).is_err());
        assert!(schedule.require_interval(30, 59, 89, 1).is_ok());
        let slow = Schedule { fps: 12., count: 1, offset: 0 };
        assert!(slow.require_interval(30, 0, 30, 4).is_err());
        assert!(slow.require_interval(30, 0, 30, 5).is_ok());
        assert!(advance_to(33, 34, |_| Ok(33)).is_err());
        assert!(advance_to(33, 34, |_| Ok(35)).is_err());
        let mut tick = 30;
        let result = advance_to(tick, 250, |batch| {
            assert!(batch <= HZ);
            if tick == 90 {
                return Err("cancelled".into());
            }
            tick += u64::from(batch.min(20));
            Ok(tick)
        });
        assert_eq!(tick, 90);
        assert_eq!(result.unwrap_err(), "cancelled");
    }

    #[test]
    fn png_budget_is_cumulative_and_never_writes_the_excess() {
        let mut used = MAX_PNG_BYTES - 3;
        let mut bytes = Vec::new();
        let mut writer = PngWriter { sink: &mut bytes, used: &mut used };
        writer.write_all(b"abc").unwrap();
        assert!(writer.write_all(b"d").is_err());
        assert_eq!(used, MAX_PNG_BYTES);
        assert_eq!(bytes, b"abc");
    }

    #[test]
    fn report_distinguishes_written_frames_from_completed_intervals() {
        let plan = parse(json!([{"capture":true},{"capture":{"video":true,"fps":60},"times":2}])).unwrap();
        let mut session = plan.session(None, std::time::Instant::now()).unwrap();
        let recording = session.recording.as_mut().unwrap();
        recording.accept_size([1280, 720]).unwrap();
        assert!(recording.accept_size([1280, 721]).is_err());
        let mut frame = json!({"frame":2, "game_time":0.5});
        recording.record(&mut frame, 2, 30);
        session.frames = 2;
        session.shots = vec![json!({"frame":1}), frame];
        let report = plan.visual_report(session, 0);
        assert_eq!(report["simulation_hz"], 60);
        assert_eq!(report["video_requested"], 2);
        assert_eq!(report["video_frames"], 1);
        assert_eq!(report["video_intervals"], 0);
        assert_eq!(report["sampling_complete"], false);
        assert_eq!(report["captures"][1]["video_step"], 2);
        assert_eq!(report["captures"][1]["video_index"], 1);
        assert_eq!(report["captures"][1]["simulation_tick"], 30);
    }
}
