use crate::database;
use crate::{Options, Result};
use rusqlite::Connection;
use serde_json::{json, Value};
use std::io::{self, BufRead, BufReader, Write};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::time::Duration;
use tokio::sync::{mpsc, oneshot};

pub type Reply = (u16, Value);

pub fn error(code: u16, message: &str) -> Reply {
    (code, json!({"error":message}))
}

fn retry() -> Reply {
    (200, json!({"ok":true, "retry":true, "retry_after_seconds":0.2}))
}

struct Message {
    request: Value,
    response: oneshot::Sender<Reply>,
}

#[derive(Clone)]
pub struct Client(mpsc::Sender<Message>);

impl Client {
    pub async fn stop(&self) {
        let (response, _) = oneshot::channel();
        let _ = self.0.send(Message { request: json!({"action":"stop"}), response }).await;
    }

    pub async fn call(&self, request: Value) -> Reply {
        let (response, rx) = oneshot::channel();
        if self.0.try_send(Message { request, response }).is_err() {
            return error(503, "Bridge busy");
        }
        rx.await.unwrap_or_else(|_| error(503, "Bridge stopped"))
    }
}

// Only the private pipe can select compatibility actions. Never dispatch on a payload field.
struct Helper {
    child: Child,
    input: Option<ChildStdin>,
    output: BufReader<ChildStdout>,
}

impl Drop for Helper {
    fn drop(&mut self) {
        self.input.take();
        let _ = self.child.wait();
    }
}

impl Helper {
    fn start(opts: &Options) -> Result<(Self, Value)> {
        let mut cmd = Command::new(&opts.python);
        cmd.args(["-I", "-u", "-c", "import sys;exec(sys.stdin.buffer.read(int(sys.argv[1])))"])
            .arg(include_bytes!("compat.py").len().to_string())
            .arg(&opts.package)
            .arg(&opts.root)
            .arg(if opts.recovery { "1" } else { "0" })
            .current_dir(&opts.package)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null());
        #[cfg(windows)]
        {
            use std::os::windows::process::CommandExt;
            cmd.creation_flags(0x08000000);
        }
        let mut child = cmd.spawn()?;
        let input = child.stdin.take().expect("piped stdin");
        let output = BufReader::new(child.stdout.take().expect("piped stdout"));
        let mut helper = Self { child, input: Some(input), output };
        let writer = helper.input.as_mut().unwrap();
        writer.write_all(include_bytes!("compat.py"))?;
        writer.flush()?;
        let init = helper.read()?;
        if !init["code"].is_object() {
            return Err("Workspace initialization failed".into());
        }
        Ok((helper, init))
    }

    fn read(&mut self) -> io::Result<Value> {
        let mut line = String::new();
        if self.output.read_line(&mut line)? == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        serde_json::from_str(&line).map_err(|_| io::ErrorKind::InvalidData.into())
    }

    fn call(&mut self, request: &Value) -> io::Result<Reply> {
        let writer = self.input.as_mut().unwrap();
        writeln!(writer, "{request}")?;
        writer.flush()?;
        let mut response = self.read()?;
        let status = match response["status"].as_u64() {
            Some(n @ 200..=599) => n as u16,
            _ => return Err(io::ErrorKind::InvalidData.into()),
        };
        Ok((status, response["body"].take()))
    }
}

pub struct Worker {
    helper: Helper,
    db: Connection,
    pub init: Value,
    dependencies: bool,
}

impl Worker {
    pub fn start_maintenance(&mut self) -> Result<()> {
        if self.helper.call(&json!({"action":"start"}))?.0 != 200 {
            return Err("Workspace maintenance failed to start".into());
        }
        Ok(())
    }

    pub fn bind_failure(&mut self, err: &io::Error) {
        if matches!(err.kind(), io::ErrorKind::AddrInUse | io::ErrorKind::PermissionDenied) {
            let _ = self.helper.call(&json!({"action":"bind_failure", "errno":err.raw_os_error(),
                                             "pid":std::process::id()}));
        }
    }

    pub fn start(opts: &Options) -> Result<Self> {
        let (helper, init) = Helper::start(opts)?;
        let mut db = Connection::open(opts.root.join(".studio-workflow/index.sqlite3"))?;
        db.busy_timeout(Duration::from_millis(100))?;
        db.execute_batch("PRAGMA synchronous=FULL; PRAGMA journal_size_limit=16777216;")?;
        database::install(&mut db, &init)?;
        let dependencies = db.query_row(
            "SELECT EXISTS(SELECT 1 FROM pragma_table_info('operations') WHERE name='depends_on')",
            [], |row| row.get(0),
        )?;
        Ok(Self { helper, db, init, dependencies })
    }

    pub fn launch(mut self) -> (Client, std::thread::JoinHandle<()>, oneshot::Receiver<()>) {
        let (tx, mut rx) = mpsc::channel::<Message>(64);
        let (stopped, done) = oneshot::channel();
        let thread = std::thread::spawn(move || {
            while let Some(job) = rx.blocking_recv() {
                if job.request["action"] == "stop" {
                    break;
                }
                if !matches!(self.helper.child.try_wait(), Ok(None)) {
                    break;
                }
                if job.response.is_closed() {
                    continue;
                }
                let response = match database::handle(&mut self.db, &self.init, self.dependencies, &job.request) {
                    Ok(Some(reply)) => reply,
                    Ok(None) => match self.helper.call(&job.request) {
                        Ok(reply) => reply,
                        Err(_) => break,
                    },
                    Err(err) => {
                        let busy = matches!(err.sqlite_error_code(), Some(
                            rusqlite::ErrorCode::DatabaseBusy | rusqlite::ErrorCode::DatabaseLocked
                        ));
                        if busy && job.request["payload"]["protocol_version"] == 3 {
                            retry()
                        } else {
                            error(500, "Workspace transaction failed")
                        }
                    }
                };
                let _ = job.response.send(response);
            }
            let _ = stopped.send(());
        });
        (Client(tx), thread, done)
    }
}
