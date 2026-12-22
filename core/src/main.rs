mod bridge;
mod daemon;
mod database;
mod events;
mod helper;
mod http;
mod worker;

use std::error::Error;
use std::ffi::OsString;
use std::io::{self, Read};
use std::path::PathBuf;

type Result<T> = std::result::Result<T, Box<dyn Error>>;

#[derive(Clone)]
struct Options {
    root: PathBuf,
    python: PathBuf,
    package: PathBuf,
    recovery: bool,
    stop_on_eof: bool,
}

impl Options {
    fn parse(args: Vec<OsString>) -> Result<Self> {
        let mut args = args.into_iter();
        let (mut root, mut python, mut package) = (None, None, None);
        let mut recovery = true;
        let mut stop_on_eof = false;
        while let Some(flag) = args.next() {
            let dst = match flag.to_str() {
                Some("--root") => &mut root,
                Some("--python") => &mut python,
                Some("--package") => &mut package,
                Some("--no-recovery") => {
                    recovery = false;
                    continue;
                }
                Some("--stop-on-eof") => {
                    stop_on_eof = true;
                    continue;
                }
                _ => return Err("Unknown bridge argument".into()),
            };
            let path = PathBuf::from(args.next().ok_or("Path required")?);
            if !path.is_absolute() || dst.replace(path).is_some() {
                return Err("Expected a single absolute path".into());
            }
        }
        Ok(Self {
            root: root.ok_or("--root required")?,
            python: python.ok_or("--python required")?,
            package: package.ok_or("--package required")?,
            recovery,
            stop_on_eof,
        })
    }
}

fn monitor_eof(enabled: bool) -> tokio::sync::oneshot::Receiver<()> {
    let (end, eof) = tokio::sync::oneshot::channel();
    if enabled {
        std::thread::spawn(move || {
            let mut buffer = [0; 512];
            while let Ok(1..) = io::stdin().read(&mut buffer) {}
            let _ = end.send(());
        });
    }
    eof
}

fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    match args.next().as_deref().and_then(std::ffi::OsStr::to_str) {
        Some(mode @ ("bridge" | "daemon")) => {
            let options = Options::parse(args.collect())?;
            let runtime = tokio::runtime::Builder::new_multi_thread()
                .worker_threads(2)
                .enable_all()
                .build()?;
            let pool = helper::Pool::new(&options);
            if mode == "daemon" {
                runtime.block_on(daemon::run(options, pool))
            } else {
                runtime.block_on(bridge::serve(options, pool, None))
            }
        }
        _ => Err("Usage: sw_core bridge|daemon --root PATH --python EXE --package PATH".into()),
    }
}
