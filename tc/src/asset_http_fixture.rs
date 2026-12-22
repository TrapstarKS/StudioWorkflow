trait Deliver: Send + Sync {
    fn register(&self, id: u64);
    fn refusal(&self, id: u64) -> Option<&'static str>;
    fn deliver(&self, id: u64) -> Checked<Vec<u8>>;
    // Whether a request for it passes ahead of the lazy ones that wait.
    fn urgent(&self, id: u64) -> bool;
    fn prefer(&self, ids: &[u64]);
}

impl<S: Source> Deliver for Broker<S> {
    fn register(&self, id: u64) {
        Broker::register(self, id);
    }

    fn refusal(&self, id: u64) -> Option<&'static str> {
        Broker::refusal(self, id)
    }

    fn deliver(&self, id: u64) -> Checked<Vec<u8>> {
        Broker::deliver(self, id)
    }

    fn urgent(&self, id: u64) -> bool {
        self.tier(id) != Tier::Lazy
    }

    // An id the request may not ask for stays where it was: showing it grants nothing.
    fn prefer(&self, ids: &[u64]) {
        self.show(ids);
    }
}

struct Channel {
    assets: Arc<dyn Deliver>,
    token: blake3::Hash,
    turns: Gate,
    closed: AtomicBool,
}

fn token() -> String {
    use std::hash::{BuildHasher, RandomState};
    // Each state is keyed by the system's randomness.
    (0..4u32).map(|part| format!("{:016x}", RandomState::new().hash_one((std::process::id(), part)))).collect()
}

// The request line of the engine's client: "GET /<token>/<id> HTTP/1.1".
fn asked(head: &[u8], channel: &Channel) -> Option<u64> {
    let line = std::str::from_utf8(head.split(|&b| b == b'\r').next()?).ok()?;
    let (token, id) = line.strip_prefix("GET /")?.strip_suffix(" HTTP/1.1")?.split_once('/')?;
    // Hashes compare in constant time.
    if blake3::hash(token.as_bytes()) != channel.token || id.is_empty() || id.len() > 19
        || !id.bytes().all(|b| b.is_ascii_digit())
    {
        return None;
    }
    id.parse().ok()
}

fn answer(mut stream: TcpStream, channel: &Channel) {
    let until = Instant::now() + REQUEST;
    let _ = stream.set_write_timeout(Some(TRANSFER));
    let mut head = Vec::new();
    let mut chunk = [0u8; 1024];
    while !head.windows(4).any(|end| end == b"\r\n\r\n") {
        let left = until.saturating_duration_since(Instant::now());
        if left.is_zero() || stream.set_read_timeout(Some(left)).is_err() {
            return;
        }
        match stream.read(&mut chunk) {
            Ok(count) if count > 0 && head.len() + count <= 8192 => head.extend_from_slice(&chunk[..count]),
            _ => return,
        }
    }
    let outcome = match asked(&head, channel) {
        Some(id) => {
            let deadline = Instant::now() + Duration::from_secs(8);
            match channel.turns.acquire(channel.assets.urgent(id), Some(deadline)) {
                None => Err(cache::BUSY),
                Some(_) if channel.closed.load(Ordering::Acquire) => return,
                Some(_turn) => channel.assets.deliver(id),
            }
        }
        None => Err(OUTSIDE),
    };
    if channel.closed.load(Ordering::Acquire) {
        return;
    }
    let (code, body) = match outcome {
        Ok(body) => (200, body),
        Err(error) => (http_code(error), Vec::new()),
    };
    let head = format!(
        "HTTP/1.1 {code} Asset\r\nContent-Type: application/octet-stream\r\nContent-Length: {}\r\n{}Connection: close\r\n\r\n",
        body.len(), if code == 429 { "Retry-After: 2\r\n" } else { "" });
    let _ = stream.write_all(head.as_bytes()).and_then(|_| stream.write_all(&body)).and_then(|_| stream.flush());
    let _ = stream.shutdown(Shutdown::Write);
}
