use crate::daemon::{self, Registration};
use crate::events::Events;
use crate::helper::Pool;
use crate::http::{self, App};
use crate::worker::Worker;
use crate::{Options, Result};
use axum::Router;
use serde_json::json;
use socket2::{Domain, Protocol, Socket, Type};
use std::fs;
use std::io::{self, Read, Write};
use std::net::{Ipv4Addr, Ipv6Addr, SocketAddr};
use std::sync::Arc;
use tokio::net::TcpListener;
use tokio::sync::Semaphore;

async fn listener(socket: TcpListener, app: Arc<App>) -> io::Result<()> {
    let router = Router::new().fallback(http::handle).with_state(app);
    axum::serve(socket, router.into_make_service_with_connect_info::<SocketAddr>()).await
}

fn bind(address: SocketAddr) -> io::Result<TcpListener> {
    let domain = if address.is_ipv6() { Domain::IPV6 } else { Domain::IPV4 };
    let socket = Socket::new(domain, Type::STREAM, Some(Protocol::TCP))?;
    if address.is_ipv6() {
        socket.set_only_v6(true)?;
    }
    #[cfg(windows)]
    {
        use std::os::windows::io::AsRawSocket;
        use windows_sys::Win32::Networking::WinSock::{
            setsockopt, WSAGetLastError, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
        };
        let flag = 1_i32.to_ne_bytes();
        // The socket and DWORD both live through the synchronous call.
        unsafe {
            if setsockopt(socket.as_raw_socket() as _, SOL_SOCKET, SO_EXCLUSIVEADDRUSE,
                          flag.as_ptr(), flag.len() as i32) != 0 {
                return Err(io::Error::from_raw_os_error(WSAGetLastError()));
            }
        }
    }
    #[cfg(not(windows))]
    socket.set_reuse_address(true)?;
    socket.bind(&address.into())?;
    socket.listen(128)?;
    socket.set_nonblocking(true)?;
    TcpListener::from_std(socket.into())
}

fn bind_v6(port: u16) -> io::Result<Option<TcpListener>> {
    match bind((Ipv6Addr::LOCALHOST, port).into()) {
        Ok(listener) => Ok(Some(listener)),
        Err(err) if matches!(err.kind(), io::ErrorKind::AddrNotAvailable | io::ErrorKind::Unsupported)
            || matches!(err.raw_os_error(), Some(97 | 47 | 10047 | 10043)) => Ok(None),
        Err(err) => Err(err),
    }
}

pub async fn serve(options: Options, pool: Pool, registration: Option<Registration>) -> Result<()> {
    let state = options.root.join(".studio-workflow");
    if !state.is_dir() || state.is_symlink() || state.join("key").is_symlink()
        || state.join("index.sqlite3").is_symlink() {
        return Err("Initialize the workspace before starting the bridge".into());
    }
    let managed = registration.is_some();
    let _supervisor = managed.then(|| daemon::acquire(&state.join("supervisor.lock"))).transpose()?;
    let lock = daemon::acquire(&state.join("bridge.lock"))?;
    let mut worker = Worker::start(&options, pool, registration.as_ref().map(|r| r.init.clone()))?;
    let init = worker.init.clone();
    let port = init["port"].as_u64().and_then(|n| u16::try_from(n).ok()).ok_or("Invalid port")?;
    let key = fs::read_to_string(state.join("key"))?.trim().to_owned();
    if !key.is_ascii() || key.is_empty() {
        return Err("Invalid bridge credential".into());
    }
    let v4 = bind((Ipv4Addr::LOCALHOST, port).into()).inspect_err(|e| worker.bind_failure(e))?;
    let v6 = bind_v6(port).inspect_err(|e| worker.bind_failure(e))?;
    let _ = fs::remove_file(state.join("bridge_bind_failed.json"));
    let events = Events::new(&options.root, &init)?;
    worker.start_maintenance()?;
    let (client, thread, stopped) = worker.launch();
    let _watcher = events.watch(&options.root, client.clone()).map_err(|_| {
        eprintln!("Native file notifications unavailable. Using safety scans.");
    });
    let installation = init["installation_id"].as_str().unwrap_or_default().to_owned();
    let app = Arc::new(App {
        init, key, events: events.clone(), client: client.clone(),
        slots: Semaphore::new(96), waits: Semaphore::new(96),
    });
    if let Some(registration) = registration {
        daemon::heartbeat(&state, true);
        let _ = registration.ready.send(());
    } else {
        println!("{}", json!({"listening":["127.0.0.1",port],"pid":std::process::id()}));
        io::stdout().flush()?;
    }
    let other = app.clone();
    let (end, eof) = tokio::sync::oneshot::channel();
    if options.stop_on_eof {
        std::thread::spawn(move || {
            let mut buffer = [0; 512];
            while let Ok(1..) = io::stdin().read(&mut buffer) {}
            let _ = end.send(());
        });
    }
    let result = tokio::select! {
        result = listener(v4, app) => result,
        result = async move {
            match v6 {
                Some(listener_v6) => listener(listener_v6, other).await,
                None => std::future::pending().await,
            }
        } => result,
        _ = stopped => Err(io::Error::other("Bridge worker stopped")),
        _ = eof, if options.stop_on_eof => Ok(()),
        _ = async {
            loop {
                if daemon::stopping(&state, &installation) {
                    break;
                }
                tokio::select! {
                    _ = events.stop.notified() => (),
                    _ = tokio::time::sleep(std::time::Duration::from_secs(5)) =>
                        daemon::heartbeat(&state, true),
                }
            }
        }, if managed => Ok(()),
    };
    client.stop().await;
    let _ = thread.join();
    if managed && result.is_ok() {
        daemon::heartbeat(&state, false);
    }
    drop(lock);
    result?;
    Ok(())
}
