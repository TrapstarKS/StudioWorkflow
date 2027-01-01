//! Fixed-size workspace cache. Every lookup requires a current grant.
#[path = "asset_broker.rs"]
mod broker;
pub(super) use broker::{Permit, TRANSFERS};
use super::{Checked, INVALID, Kind, LARGE_BYTES, MAX_BYTES, TIMEOUT, held};
use std::collections::BTreeMap;
use std::fs::{self, File, Metadata, TryLockError};
use std::io::{ErrorKind, Read, Write};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

const UNSAFE: &str = "asset_auth: unsafe workspace cache path";
const IO: &str = "asset_auth: private asset cache unavailable";
const WAIT: Duration = super::TRANSFER;
// A seed must publish, so it waits for the parallel worker or the other run holding its lock.
const SEED_WAIT: Duration = Duration::from_secs(30);
const LOCKS: usize = 256;
pub(super) const BUSY: &str = "asset_auth: busy private cache slot";
// (largest payload, slots), for the 16384 assets one place may name. Slot counts are multiples of
// LOCKS, so every probe of a key shares its lock. A file is as large as its payload, so the bound
// (about 16.6 GiB if every slot were full) is far above DISK_BYTES, which trims the folder. A place
// with dozens of large files needs the room: one that finds none of its slots free is downloaded each time.
const TIERS: [(usize, usize); 6] = [
    (16 * 1024, 8192), (64 * 1024, 8192), (256 * 1024, 8192),
    (1024 * 1024, 2048), (MAX_BYTES, 1024), (LARGE_BYTES, 512),
];
// v1 keyed entries by file path and CDN host, and is left untouched.
const FOLDER: &str = "private-play-assets-v2";
// What the folder may hold once a request is over. The entries stored first go first.
const DISK_BYTES: u64 = 4 * 1024 * 1024 * 1024;

/// What a request does with the entries of the folder. None of them replaces a grant.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub(super) enum Policy {
    Use,
    /// Downloads again and replaces what was stored.
    Refresh,
    /// Reads and writes no asset bytes.
    Off,
}

fn redirected(meta: &Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return true;
        }
    }
    meta.file_type().is_symlink()
}

fn direct_directory(dir: &Path) -> bool {
    dir.ancestors().filter(|p| !p.as_os_str().is_empty()).all(|p| {
        fs::symlink_metadata(p).is_ok_and(|m| m.is_dir() && !redirected(&m))
    })
}

pub(super) fn plain_file(path: &Path) -> bool {
    path.parent().is_some_and(direct_directory)
        && fs::symlink_metadata(path).is_ok_and(|m| m.is_file() && !redirected(&m))
}

fn regular(path: &Path) -> Checked<bool> {
    match fs::symlink_metadata(path) {
        Ok(meta) if meta.is_file() && !redirected(&meta) => {
            #[cfg(unix)]
            {
                use std::os::unix::fs::MetadataExt;
                if meta.nlink() != 1 {
                    return Err(UNSAFE);
                }
            }
            Ok(true)
        }
        Ok(_) => Err(UNSAFE),
        Err(e) if e.kind() == ErrorKind::NotFound => Ok(false),
        Err(_) => Err(IO),
    }
}

struct Directory {
    path: PathBuf,
    #[cfg(unix)]
    handle: File,
    #[cfg(windows)]
    _handles: Vec<File>,
}

enum Mode { Read, Marker, Lock, Create }

impl Directory {
    fn open(&self, path: &Path, mode: Mode) -> Checked<File> {
        self.open_sized(path, mode).map(|(file, _)| file)
    }

    fn slot(&self, tier: usize, number: usize) -> PathBuf {
        self.path.join(format!("{tier}-{number:04x}.bin"))
    }
}

fn slot_id(name: &std::ffi::OsStr) -> Option<(usize, usize)> {
    let (tier, number) = name.to_str()?.strip_suffix(".bin")?.split_once('-')?;
    if tier.len() != 1 || number.len() != 4 || !number.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')) {
        return None;
    }
    let tier = tier.parse::<usize>().ok()?;
    let number = usize::from_str_radix(number, 16).ok()?;
    (number < TIERS.get(tier)?.1).then_some((tier, number))
}

#[cfg(windows)]
impl Directory {
    fn pin(path: PathBuf) -> Checked<Self> {
        use std::os::windows::fs::OpenOptionsExt;
        const FILE_LIST_DIRECTORY: u32 = 0x01;
        const FILE_READ_ATTRIBUTES: u32 = 0x80;
        let mut handles = Vec::new();
        // Attribute-only opens do not enforce the denial of FILE_SHARE_DELETE.
        for parent in path.ancestors().collect::<Vec<_>>().into_iter().rev() {
            let file = File::options().access_mode(FILE_LIST_DIRECTORY | FILE_READ_ATTRIBUTES)
                .share_mode(3).custom_flags(0x02200000)
                .open(parent).map_err(|_| IO)?;
            let meta = file.metadata().map_err(|_| IO)?;
            if !meta.is_dir() || redirected(&meta) {
                return Err(UNSAFE);
            }
            handles.push(file);
        }
        Ok(Self { path, _handles: handles })
    }

    fn open_sized(&self, path: &Path, mode: Mode) -> Checked<(File, u64)> {
        use std::os::windows::fs::OpenOptionsExt;
        let mut options = File::options();
        match mode {
            Mode::Read => options.read(true).share_mode(1),
            Mode::Marker => options.read(true).share_mode(1 | 4),
            Mode::Lock => options.read(true).write(true).create(true).share_mode(3),
            Mode::Create => options.write(true).create_new(true).share_mode(0),
        };
        let file = options.custom_flags(0x00200000).open(path).map_err(|_| IO)?;
        let meta = file.metadata().map_err(|_| IO)?;
        if redirected(&meta) || !meta.is_file() {
            return Err(UNSAFE);
        }
        Ok((file, meta.len()))
    }

    fn remove(&self, path: &Path) -> std::io::Result<()> { fs::remove_file(path) }
    fn replace(&self, from: &Path, to: &Path) -> std::io::Result<()> { fs::rename(from, to) }
}

#[cfg(unix)]
impl Directory {
    fn pin(path: PathBuf) -> Checked<Self> {
        use std::os::unix::fs::MetadataExt;
        let dir = Self::pin_owned(path)?;
        if dir.handle.metadata().map_err(|_| IO)?.mode() & 0o077 != 0 {
            return Err(UNSAFE);
        }
        Ok(dir)
    }

    fn pin_owned(path: PathBuf) -> Checked<Self> {
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        let handle = File::options().read(true).custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(&path).map_err(|_| IO)?;
        let meta = handle.metadata().map_err(|_| IO)?;
        // SAFETY: geteuid has no preconditions.
        if meta.uid() != unsafe { libc::geteuid() } {
            return Err(UNSAFE);
        }
        Ok(Self { path, handle })
    }

    fn name(path: &Path) -> std::io::Result<std::ffi::CString> {
        use std::os::unix::ffi::OsStrExt;
        Ok(std::ffi::CString::new(path.file_name().ok_or(ErrorKind::InvalidInput)?.as_bytes())?)
    }

    fn open_sized(&self, path: &Path, mode: Mode) -> Checked<(File, u64)> {
        use std::os::fd::{AsRawFd, FromRawFd};
        use std::os::unix::fs::MetadataExt;
        let name = Self::name(path).map_err(|_| UNSAFE)?;
        let flags = libc::O_NOFOLLOW | libc::O_NONBLOCK | libc::O_CLOEXEC | match mode {
            Mode::Read | Mode::Marker => libc::O_RDONLY,
            Mode::Lock => libc::O_RDWR | libc::O_CREAT,
            Mode::Create => libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
        };
        // SAFETY: one NUL-terminated component and a borrowed directory descriptor.
        let open = || unsafe { libc::openat(self.handle.as_raw_fd(), name.as_ptr(), flags, 0o600 as libc::c_int) };
        let fd = open();
        // Concurrent first opens of a lock on APFS can report ENOENT despite O_CREAT.
        #[cfg(target_os = "macos")]
        let fd = if fd < 0 && matches!(mode, Mode::Lock)
            && std::io::Error::last_os_error().kind() == ErrorKind::NotFound
        {
            open()
        } else {
            fd
        };
        if fd < 0 {
            return Err(IO);
        }
        // SAFETY: openat transferred ownership of the new descriptor.
        let file = unsafe { File::from_raw_fd(fd) };
        let meta = file.metadata().map_err(|_| IO)?;
        if !meta.is_file() || meta.nlink() != 1 {
            return Err(UNSAFE);
        }
        Ok((file, meta.len()))
    }

    fn remove(&self, path: &Path) -> std::io::Result<()> {
        use std::os::fd::AsRawFd;
        let name = Self::name(path)?;
        // SAFETY: the borrowed descriptor and name outlive this call.
        if unsafe { libc::unlinkat(self.handle.as_raw_fd(), name.as_ptr(), 0) } == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }

    fn replace(&self, from: &Path, to: &Path) -> std::io::Result<()> {
        use std::os::fd::AsRawFd;
        let fd = self.handle.as_raw_fd();
        let (from, to) = (Self::name(from)?, Self::name(to)?);
        // SAFETY: both names are single components in the same pinned directory.
        if unsafe { libc::renameat(fd, from.as_ptr(), fd, to.as_ptr()) } == 0 {
            Ok(())
        } else {
            Err(std::io::Error::last_os_error())
        }
    }
}

pub(super) struct Cache {
    dir: Option<Arc<Directory>>,
    pub(super) network: broker::Network,
    pub(super) transfers: broker::Transfers,
    wrote: AtomicBool,
    closed: AtomicBool,
    // What a grant may be reused for: one file or one vouched place. Stored bytes go by `entries`,
    // which every file of a workspace shares.
    scope: blake3::Hasher,
    entries: blake3::Hasher,
    seed: bool,
    policy: Policy,
    // Hints for repeat reads, never a substitute for checking the full entry.
    known: Mutex<BTreeMap<[u8; 32], (usize, usize)>>,
    limit: u64,
}

const WORKSPACE: &str = "seed_assets requires a saved file in a .studio-workflow workspace or beside it";

fn workspace(file: &Path) -> Option<PathBuf> {
    file.ancestors().skip(1).find(|p| p.file_name().is_some_and(|n| n == ".studio-workflow"))
        .map(Path::to_path_buf)
        .or_else(|| file.parent().map(|p| p.join(".studio-workflow")).filter(|p| p.exists()))
        .or_else(|| file.ancestors().skip(2).find(|p| plain_file(&p.join("studio-workflow.json")))
            .map(|p| p.join(".studio-workflow")).filter(|p| p.exists()))
}

// One folder only this account opens. The parent must exist and be a real folder.
fn made_in(parent: &Path, name: &str) -> Checked<Directory> {
    let dir = parent.join(name);
    #[cfg_attr(not(unix), allow(unused_mut))]
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    if let Err(e) = builder.create(&dir) && e.kind() != ErrorKind::AlreadyExists {
        return Err(IO);
    }
    if !direct_directory(&dir) {
        return Err(UNSAFE);
    }
    Directory::pin(dir)
}

fn private(home: &Path) -> Option<Directory> {
    let ours = direct_directory(home).then(|| made_in(home, ".studioworkflow").ok()).flatten()?;
    made_in(&ours.path, "network").ok()
}

pub(super) fn require_workspace(file: &Path) -> Checked<()> {
    let state = workspace(&std::path::absolute(file).map_err(|_| IO)?).ok_or(WORKSPACE)?;
    direct_directory(&state).then_some(()).ok_or(UNSAFE)
}

impl Cache {
    /// `place` is the published place the host vouches for: its saved versions share entries, per
    /// workspace and account. Without it the files of a workspace share them, per account.
    pub(super) fn new(file: &Path, principal: u64, place: Option<u64>) -> Checked<Self> {
        let file = std::path::absolute(file).map_err(|_| IO)?;
        let state = workspace(&file);
        let mut scope = blake3::Hasher::new();
        scope.update(&principal.to_le_bytes());
        let mut shared = scope.clone();
        match place {
            Some(place) => {
                // No path is this long, so a place can never collide with a file.
                scope.update(&u64::MAX.to_le_bytes());
                scope.update(b"place");
                scope.update(&place.to_le_bytes());
            }
            None => {
                let path = file.as_os_str().as_encoded_bytes();
                scope.update(&(path.len() as u64).to_le_bytes());
                scope.update(path);
            }
        }
        let entries = match (place, &state) {
            (None, Some(state)) => {
                shared.update(&u64::MAX.to_le_bytes());
                shared.update(b"workspace");
                shared.update(state.as_os_str().as_encoded_bytes());
                shared
            }
            _ => scope.clone(),
        };
        let made = |dir: Option<Directory>| {
            let dir = dir.map(Arc::new);
            Self {
                network: broker::Network::new(dir.clone()),
                transfers: broker::Transfers::of_computer(),
                dir, scope, entries, seed: false, policy: Policy::Use, wrote: AtomicBool::new(false),
                closed: AtomicBool::new(false),
                known: Mutex::new(BTreeMap::new()), limit: DISK_BYTES,
            }
        };
        // Never create a workspace beside an arbitrary input file.
        let Some(state) = state else { return Ok(made(None)) };
        if !direct_directory(&state) {
            return Err(UNSAFE);
        }
        made_in(&state, FOLDER).map(|dir| made(Some(dir)))
    }

    pub(super) fn close(&self) {
        self.closed.store(true, Ordering::Release);
    }

    pub(super) fn with(mut self, policy: Policy) -> Self {
        if policy == Policy::Off {
            self.dir = None;
        }
        self.policy = policy;
        self
    }

    /// Whether what is downloaded stays for a later request.
    pub(super) fn keeps(&self) -> bool {
        self.dir.is_some()
    }

    pub(super) fn permission_scope(&self) -> Option<blake3::Hash> {
        if self.seed || self.policy != Policy::Use {
            return None;
        }
        let mut scope = self.scope.clone();
        scope.update(self.dir.as_ref()?.path.as_os_str().as_encoded_bytes());
        Some(scope.finalize())
    }

    pub(super) fn label(&self) -> &'static str {
        match (&self.dir, self.policy) {
            (None, _) => "off",
            (Some(_), Policy::Refresh) => "refresh",
            (Some(_), _) => "use",
        }
    }

    pub(super) fn require_disk(&mut self) -> Checked<()> {
        if self.dir.is_none() {
            return Err(WORKSPACE);
        }
        self.seed = true;
        Ok(())
    }

    /// Brings the folder back under its size. Returns how many entries were removed. An entry
    /// another request is using is left for the next time.
    pub(super) fn trim(&self) -> usize {
        let Some(dir) = &self.dir else { return 0 };
        if !self.wrote.load(Ordering::Relaxed) {
            return 0;
        }
        let Ok(Some(_sweep)) = lock(dir, &dir.path.join("trim.lock"), Instant::now(), Duration::ZERO) else { return 0 };
        let Ok(entries) = fs::read_dir(&dir.path) else { return 0 };
        let mut stored = Vec::new();
        let mut total = 0u64;
        for entry in entries.take(65_536).flatten() {
            let Some((tier, number)) = slot_id(&entry.file_name()) else { continue };
            let Ok(meta) = entry.metadata() else { continue };
            if !meta.is_file() || redirected(&meta) {
                continue;
            }
            total = total.saturating_add(meta.len());
            // For equal slot numbers the single-digit tier gives the same order as the full path.
            stored.push((meta.modified().unwrap_or(std::time::UNIX_EPOCH), meta.len(), number, tier));
        }
        if total <= self.limit {
            return 0;
        }
        stored.sort_unstable();
        let mut removed = 0;
        for (modified, size, number, tier) in stored {
            if total <= self.limit {
                break;
            }
            let path = dir.slot(tier, number);
            // The lock of the slot's key, as `content` takes it.
            let guard = lock(dir, &dir.path.join(format!("{:02x}.lock", number % LOCKS)), Instant::now(), Duration::ZERO);
            if matches!(guard, Ok(Some(_))) && regular(&path) == Ok(true)
                && fs::symlink_metadata(&path).is_ok_and(|m| m.len() == size && m.modified().ok() == Some(modified))
                && dir.remove(&path).is_ok()
            {
                total -= size;
                removed += 1;
            }
        }
        removed
    }

    // `content` is the CDN's name for the bytes: never the host, and never the signed query.
    fn key(&self, id: u64, kind: Kind, content: &str) -> blake3::Hash {
        let mut key = self.entries.clone();
        key.update(&id.to_le_bytes());
        key.update(&(kind as u64).to_le_bytes());
        key.update(content.as_bytes());
        key.finalize()
    }

    fn remember(&self, key: blake3::Hash, tier: usize, number: usize) {
        let mut known = held(&self.known);
        if known.len() < super::MAX_ASSETS * 2 {
            known.insert(*key.as_bytes(), (tier, number));
        }
    }

    pub(super) fn content(
        &self, id: u64, kind: Kind, content: &str, deadline: Instant, download: impl FnOnce() -> Checked<Vec<u8>>,
    ) -> Checked<(Vec<u8>, bool)> {
        let key = self.key(id, kind, content);
        let index = usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]));
        let mut slots = [None; TIERS.len()];
        let mut previous = Vec::new();
        // The low eight bits select the same lock for every colliding slot in all tiers.
        let guard = if let Some(dir) = &self.dir {
            if !direct_directory(&dir.path) {
                return Err(UNSAFE);
            }
            let wait = if self.seed { SEED_WAIT } else { WAIT };
            let guard = lock(dir, &dir.path.join(format!("{:02x}.lock", index % LOCKS)), deadline, wait)?;
            if guard.is_some() {
                let hint = held(&self.known).get(key.as_bytes()).copied();
                if let Some((tier, number)) = hint {
                    let path = dir.slot(tier, number);
                    if regular(&path)? && let Entry::Hit(bytes) = read(dir, &path, key, TIERS[tier].0, Policy::Use)?
                        && kind.accepts(&bytes)
                    {
                        return Ok((bytes, true));
                    }
                    held(&self.known).remove(key.as_bytes());
                }
                // Try primary slots first. Trimming can leave a gap before a collision.
                for offset in 0..4 {
                    for (tier, &(limit, count)) in TIERS.iter().enumerate() {
                        if offset >= count / LOCKS {
                            continue;
                        }
                        let number = (index + offset * LOCKS) % count;
                        let path = dir.slot(tier, number);
                        if !regular(&path)? {
                            slots[tier].get_or_insert(number);
                            continue;
                        }
                        match read(dir, &path, key, limit, self.policy)? {
                            Entry::Hit(bytes) if kind.accepts(&bytes) => {
                                self.remember(key, tier, number);
                                return Ok((bytes, true));
                            }
                            Entry::MatchingHeader => previous.push((tier, number)),
                            Entry::Other => continue,
                            Entry::Replace | Entry::Hit(_) => slots[tier] = Some(number),
                        }
                    }
                }
            } else {
                return Err(if Instant::now() >= deadline { TIMEOUT } else { BUSY });
            }
            guard
        } else {
            None
        };
        if Instant::now() >= deadline {
            return Err(TIMEOUT);
        }
        let bytes = download()?;
        if Instant::now() >= deadline {
            return Err(TIMEOUT);
        }
        let valid = kind.validate_before(&bytes, Some(deadline));
        if Instant::now() >= deadline {
            return Err(TIMEOUT);
        }
        if !valid {
            return Err(INVALID);
        }
        if self.closed.load(Ordering::Acquire) {
            return Err(super::CHANNEL);
        }
        if guard.is_some() && let Some(dir) = &self.dir {
            let tier = TIERS.iter().position(|&(limit, _)| bytes.len() <= limit).ok_or(INVALID)?;
            let number = previous.iter().find_map(|&(old, n)| (old == tier).then_some(n))
                .or(slots[tier]).unwrap_or(index % TIERS[tier].1);
            publish(dir, &dir.slot(tier, number), key, &bytes)?;
            self.wrote.store(true, Ordering::Relaxed);
            // A refresh can change size tiers. Retire old copies under the same lock, only after publication.
            for (old, n) in previous {
                if (old, n) == (tier, number) {
                    continue;
                }
                let path = dir.slot(old, n);
                if regular(&path)? && matches!(read(dir, &path, key, TIERS[old].0, Policy::Refresh)?, Entry::MatchingHeader) {
                    dir.remove(&path).map_err(|_| IO)?;
                }
            }
            self.remember(key, tier, number);
        }
        Ok((bytes, false))
    }
}

fn lock(dir: &Directory, path: &Path, deadline: Instant, wait: Duration) -> Checked<Option<File>> {
    regular(path)?;
    let file = dir.open(path, Mode::Lock)?;
    let until = deadline.min(Instant::now() + wait);
    loop {
        match file.try_lock() {
            Ok(()) => return Ok(Some(file)),
            Err(TryLockError::WouldBlock) => {
                let left = until.saturating_duration_since(Instant::now());
                if left.is_zero() {
                    return Ok(None);
                }
                std::thread::sleep(left.min(Duration::from_millis(15)));
            }
            Err(TryLockError::Error(_)) => return Err(IO),
        }
    }
}

/// Forgets the refusals (HTTP 401 and 403) the engine recorded under one of its cache roots, so
/// the next run asks again. Any other reason, name or kind of file stays.
pub(super) fn forget_denials(root: &Path) -> usize {
    if !direct_directory(root) {
        return 0;
    }
    let mut removed = 0;
    let Ok(kinds) = fs::read_dir(root) else { return 0 };
    for kind in kinds.flatten() {
        let folder = kind.path();
        if !direct_directory(&folder) {
            continue;
        }
        #[cfg(unix)]
        let Ok(dir) = Directory::pin_owned(folder) else { continue };
        #[cfg(windows)]
        let Ok(dir) = Directory::pin(folder) else { continue };
        let Ok(entries) = fs::read_dir(&dir.path) else { continue };
        for entry in entries.flatten() {
            let name = entry.file_name();
            let id = name.to_str().and_then(|name| name.strip_suffix(".fail")).unwrap_or("");
            if id.len() > 19 || !id.bytes().all(|b| b.is_ascii_digit()) || !id.parse::<i64>().is_ok_and(|v| v > 0) {
                continue;
            }
            let path = entry.path();
            if regular(&path) == Ok(true) && denial(&dir, &path) && dir.remove(&path).is_ok() {
                removed += 1;
            }
        }
    }
    removed
}

// The engine writes the reason, then "place-context <id>" when the request named a place.
fn denial(dir: &Directory, path: &Path) -> bool {
    let Ok(file) = dir.open(path, Mode::Read) else { return false };
    let mut text = String::new();
    if file.take(257).read_to_string(&mut text).is_err() || text.len() > 256 {
        return false;
    }
    let mut lines = text.lines();
    let reason = lines.next().unwrap_or("").trim().to_ascii_lowercase();
    matches!(reason.as_str(), "http 401" | "http 403")
        && lines.all(|line| line.trim().is_empty() || line.strip_prefix("place-context ")
            .is_some_and(|place| !place.trim().is_empty() && place.trim().bytes().all(|b| b.is_ascii_digit())))
}

enum Entry {
    Other,
    Replace,
    MatchingHeader,
    Hit(Vec<u8>),
}

fn read(dir: &Directory, path: &Path, key: blake3::Hash, limit: usize, policy: Policy) -> Checked<Entry> {
    let (file, size) = dir.open_sized(path, Mode::Read)?;
    read_entry(file, size, key, limit, policy)
}

fn read_entry(mut file: impl Read, size: u64, key: blake3::Hash, limit: usize, policy: Policy) -> Checked<Entry> {
    let mut header = [0u8; 64];
    if file.read_exact(&mut header).is_err() {
        return Ok(Entry::Replace);
    }
    if header[..32] != key.as_bytes()[..] {
        return Ok(Entry::Other);
    }
    // Refresh needs the old key to distinguish a collision, but discards the old payload.
    if policy == Policy::Refresh {
        return Ok(Entry::MatchingHeader);
    }
    // The size from the checked handle only guides allocation. Always probe for excess bytes.
    let expected = size.saturating_sub(header.len() as u64).min(limit as u64) as usize;
    let mut bytes = Vec::with_capacity(expected + 1);
    file.take(limit as u64 + 1).read_to_end(&mut bytes).map_err(|_| IO)?;
    if bytes.len() > limit || header[32..] != blake3::hash(&bytes).as_bytes()[..] {
        return Ok(Entry::Replace);
    }
    Ok(Entry::Hit(bytes))
}

fn publish(dir: &Directory, path: &Path, key: blake3::Hash, bytes: &[u8]) -> Checked<()> {
    if !direct_directory(path.parent().ok_or(UNSAFE)?) {
        return Err(UNSAFE);
    }
    regular(path)?;
    let tmp = path.with_extension("tmp");
    if regular(&tmp)? {
        dir.remove(&tmp).map_err(|_| IO)?;
    }
    let mut file = dir.open(&tmp, Mode::Create)?;
    let mut header = [0u8; 64];
    header[..32].copy_from_slice(key.as_bytes());
    header[32..].copy_from_slice(blake3::hash(bytes).as_bytes());
    let written = file.write_all(&header).and_then(|_| file.write_all(bytes));
    drop(file);
    if written.and_then(|_| dir.replace(&tmp, path)).is_err() {
        let _ = dir.remove(&tmp);
        return Err(IO);
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::{Barrier, atomic::{AtomicUsize, Ordering}};

    const DATA: &[u8] = b"OggS test media payload";

    fn fixture() -> (PathBuf, Cache) {
        let root = crate::scratch().unwrap();
        #[cfg(unix)]
        let root = root.canonicalize().unwrap();
        fs::create_dir(root.join(".studio-workflow")).unwrap();
        let cache = Cache::new(&root.join("local.rbxl"), 11, None).unwrap();
        (root, cache)
    }

    fn entry_bytes(key: blake3::Hash) -> Vec<u8> {
        [key.as_bytes().as_slice(), blake3::hash(DATA).as_bytes().as_slice(), DATA].concat()
    }

    #[test]
    fn refresh_probes_only_the_header_and_respects_collisions() {
        let key = blake3::hash(b"first");
        let entry = entry_bytes(key);
        for candidate in [key, blake3::hash(b"other")] {
            let mut reader = entry.as_slice();
            let result = read_entry(&mut reader, entry.len() as u64, candidate, DATA.len(), Policy::Refresh).unwrap();
            assert!(matches!((candidate == key, result), (true, Entry::MatchingHeader) | (false, Entry::Other)));
            assert_eq!(reader, DATA);
        }
    }

    #[test]
    fn a_changed_size_never_hides_bytes_or_relaxes_the_read_limit() {
        let key = blake3::hash(b"asset");
        let mut entry = entry_bytes(key);
        for size in [0, u64::MAX] {
            let result = read_entry(entry.as_slice(), size, key, DATA.len(), Policy::Use).unwrap();
            assert!(matches!(result, Entry::Hit(bytes) if bytes == DATA));
        }
        let size = entry.len() as u64;
        entry.extend_from_slice(b"extra");
        let mut reader = entry.as_slice();
        assert!(matches!(read_entry(&mut reader, size, key, DATA.len(), Policy::Use), Ok(Entry::Replace)));
        assert_eq!(reader, b"xtra");
    }

    #[test]
    fn changing_the_directory_name_cannot_redirect_a_cache_publication() {
        let (root, cache) = fixture();
        let dir = cache.dir.as_ref().unwrap();
        let moved = root.join("original");
        let change = fs::rename(&dir.path, &moved);
        #[cfg(windows)]
        let (path, parent, moved_parent) = {
            assert!(change.is_err());
            let parent = dir.path.parent().unwrap().to_owned();
            let moved_parent = root.join("moved-parent");
            assert!(fs::rename(&parent, &moved_parent).is_err());
            (dir.path.clone(), parent, moved_parent)
        };
        #[cfg(unix)]
        {
            change.unwrap();
            fs::create_dir(&dir.path).unwrap();
            let target = dir.path.join("00.bin");
            publish(dir, &target, cache.key(1, Kind::Sound, "a"), DATA).unwrap();
            assert!(!target.exists());
            assert!(moved.join("00.bin").is_file());
        }
        drop(cache);
        #[cfg(windows)]
        {
            fs::rename(path, &moved).unwrap();
            fs::rename(parent, moved_parent).unwrap();
        }
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn colliding_small_assets_can_both_be_seeded_and_reused() {
        let (root, cache) = fixture();
        let mut seen = std::collections::BTreeMap::new();
        let (one, two) = (1..=TIERS[0].1 as u64 + 1).find_map(|id| {
            let key = cache.key(id, Kind::Sound, "a");
            let index = usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]));
            seen.insert(index % TIERS[0].1, id).map(|first| (first, id))
        }).unwrap();
        let until = Instant::now() + Duration::from_secs(3);
        for id in [one, two] {
            assert!(!cache.content(id, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1);
        }
        for id in [one, two] {
            assert!(cache.content(id, Kind::Sound, "a", until, || unreachable!()).unwrap().1);
        }
        let key = cache.key(one, Kind::Sound, "a");
        let index = usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]));
        let primary = cache.dir.as_ref().unwrap().path.join(format!("0-{:04x}.bin", index % TIERS[0].1));
        fs::remove_file(primary).unwrap();
        drop(cache);
        let reader = Cache::new(&root.join("local.rbxl"), 11, None).unwrap();
        assert!(reader.content(two, Kind::Sound, "a", until, || unreachable!()).unwrap().1);
        drop(reader);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn large_assets_that_share_a_lock_are_all_kept_and_an_older_slot_is_still_read() {
        let (root, cache) = fixture();
        let index = |id| {
            let key = cache.key(id, Kind::Sound, "a");
            usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]))
        };
        let ids: Vec<u64> = (1..).filter(|&id| index(id) % LOCKS == index(1) % LOCKS).take(4).collect();
        let mut large = DATA.to_vec();
        large.resize(1024 * 1024 + 1, 0);
        let until = Instant::now() + Duration::from_secs(20);
        for &id in &ids {
            assert!(!cache.content(id, Kind::Sound, "a", until, || Ok(large.clone())).unwrap().1);
        }
        for &id in &ids {
            assert!(cache.content(id, Kind::Sound, "a", until, || unreachable!()).unwrap().1);
        }
        // There were 512 of these slots.
        let folder = cache.dir.as_ref().unwrap().path.clone();
        let old = folder.join(format!("4-{:04x}.bin", index(1) % 512));
        let known = held(&cache.known).get(cache.key(1, Kind::Sound, "a").as_bytes()).copied().unwrap();
        let now = folder.join(format!("4-{:04x}.bin", known.1));
        if now != old {
            fs::rename(now, old).unwrap();
        }
        drop(cache);
        let reader = Cache::new(&root.join("local.rbxl"), 11, None).unwrap();
        assert!(reader.content(1, Kind::Sound, "a", until, || unreachable!()).unwrap().1);
        drop(reader);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn five_concurrent_readers_publish_one_successful_download() {
        let (root, cache) = fixture();
        let file = root.join("local.rbxl");
        let downloads = AtomicUsize::new(0);
        let ready = Barrier::new(5);
        std::thread::scope(|scope| {
            for _ in 0..5 {
                scope.spawn(|| {
                    ready.wait();
                    let reader = Cache::new(&file, 11, None).unwrap();
                    let (bytes, _) = reader.content(1, Kind::Sound, "a", Instant::now() + Duration::from_secs(3), || {
                        downloads.fetch_add(1, Ordering::SeqCst);
                        Ok(DATA.to_vec())
                    }).unwrap();
                    assert_eq!(bytes, DATA);
                });
            }
        });
        assert_eq!(downloads.load(Ordering::SeqCst), 1);
        let until = Instant::now() + Duration::from_secs(3);
        assert!(cache.content(1, Kind::Sound, "a", until, || unreachable!()).unwrap().1);
        drop(cache);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn a_contended_slot_never_falls_back_to_a_duplicate_transfer() {
        let (root, cache) = fixture();
        let key = cache.key(1, Kind::Sound, "a");
        let dir = cache.dir.as_ref().unwrap();
        let path = dir.path.join(format!("{:02x}.lock", key.as_bytes()[0]));
        let writer = lock(dir, &path, Instant::now(), Duration::ZERO).unwrap().unwrap();
        let deadline = Instant::now() + Duration::from_millis(10);
        assert_eq!(cache.content(1, Kind::Sound, "a", deadline, || unreachable!()), Err(TIMEOUT));
        drop(writer);
        drop(cache);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn games_of_different_workspaces_divide_the_transfer_slots_of_the_computer() {
        let home = crate::scratch().unwrap();
        #[cfg(unix)]
        let home = home.canonicalize().unwrap();
        let open = || broker::Transfers::new(Some(Arc::new(private(&home).unwrap())));
        // Each stands for the process of one game.
        let (first, second) = (open(), open());
        let brief = || Instant::now() + Duration::from_millis(60);
        // A free slot is always found, however busy the computer is.
        let free = || Instant::now() + Duration::from_secs(10);
        let mut one: Vec<_> = (0..TRANSFERS / 2).map(|_| first.acquire(free()).unwrap()).collect();
        let two: Vec<_> = (0..TRANSFERS / 2).map(|_| second.acquire(free()).unwrap()).collect();
        assert!(first.acquire(brief()).is_err() && second.acquire(brief()).is_err(), "together they never pass the limit");
        one.pop();
        let taken = second.acquire(free()).unwrap();
        assert!(first.acquire(brief()).is_err());
        drop((one, two, taken));
        // A game alone has them all.
        let alone: Vec<_> = (0..TRANSFERS).map(|_| first.acquire(free()).unwrap()).collect();
        assert_eq!(alone.len(), TRANSFERS);
        drop((alone, first, second));
        assert!(private(&home.join("absent")).is_none(), "without a home the limit is the process's own");
        fs::remove_dir_all(home).unwrap();
    }

    #[test]
    fn a_download_that_ends_leaves_its_slot_to_one_that_waits_in_the_same_game() {
        let home = crate::scratch().unwrap();
        #[cfg(unix)]
        let home = home.canonicalize().unwrap();
        let open = || broker::Transfers::new(Some(Arc::new(private(&home).unwrap())));
        let (game, other) = (open(), open());
        let brief = || Instant::now() + Duration::from_millis(60);
        let free = || Instant::now() + Duration::from_secs(10);
        let mut taken: Vec<_> = (0..TRANSFERS).map(|_| game.acquire(free()).unwrap()).collect();
        // Many wait at once, and each gets one as they come back.
        std::thread::scope(|threads| {
            let waiting: Vec<_> = (0..12).map(|_| threads.spawn(|| game.acquire(free()).map(drop))).collect();
            std::thread::sleep(Duration::from_millis(30));
            assert!(waiting.iter().all(|thread| !thread.is_finished()));
            taken.truncate(TRANSFERS - 2);
            assert!(waiting.into_iter().all(|thread| thread.join().unwrap().is_ok()));
        });
        // Those that gave up, or are done, hold nothing back from the other game.
        let rest: Vec<_> = (0..2).map(|_| other.acquire(free()).unwrap()).collect();
        assert!(game.acquire(brief()).is_err() && other.acquire(brief()).is_err());
        drop(taken);
        let all: Vec<_> = (2..TRANSFERS).map(|_| other.acquire(free()).unwrap()).collect();
        drop((rest, all, game, other));
        fs::remove_dir_all(home).unwrap();
    }

    #[test]
    fn independent_workspace_handles_share_http_capacity_and_cooldown_even_when_cache_is_off() {
        let (root, cache) = fixture();
        let (other_root, other) = fixture();
        let peer = Cache::new(&root.join("second.rbxl"), 22, Some(7)).unwrap().with(Policy::Off);
        let later = || Instant::now() + Duration::from_secs(3);
        let soon = || Instant::now() + Duration::from_millis(20);
        let mut held: Vec<_> = (0..super::super::WORKERS).map(|_| cache.network.turn(later()).unwrap()).collect();
        assert!(matches!(peer.network.turn(soon()), Err(TIMEOUT)));
        assert!(other.network.turn(later()).is_ok());
        held.pop();
        assert!(peer.network.turn(later()).is_ok());
        drop(held);
        peer.network.throttle(Duration::from_secs(5), later()).unwrap();
        assert!(matches!(cache.network.turn(soon()), Err(super::super::LIMITED)));
        assert!(other.network.turn(later()).is_ok());
        let marker = root.join(".studio-workflow").join(FOLDER).join("http.pause");
        assert_eq!(fs::metadata(marker).unwrap().len(), 8);
        drop((cache, peer, other));
        fs::remove_dir_all(root).unwrap();
        fs::remove_dir_all(other_root).unwrap();
    }

    #[test]
    fn incomplete_writes_digest_mismatches_and_failed_fetches_are_never_hits() {
        let (root, cache) = fixture();
        let dir = cache.dir.as_ref().unwrap();
        let key = cache.key(1, Kind::Sound, "a");
        let index = usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]));
        let slot = dir.path.join(format!("0-{:04x}.bin", index % TIERS[0].1));
        let until = Instant::now() + Duration::from_secs(3);
        let read = |bytes: &[u8]| cache.content(1, Kind::Sound, "a", until, || Ok(bytes.to_vec()));
        assert!(read(b"<html>not authorized</html>").is_err());
        assert!(!slot.exists());
        fs::write(slot.with_extension("tmp"), b"interrupted").unwrap();
        fs::write(&slot, b"truncated").unwrap();
        assert!(!read(DATA).unwrap().1);
        let mut payload = fs::read(&slot).unwrap();
        *payload.last_mut().unwrap() ^= 1;
        fs::write(&slot, payload).unwrap();
        assert!(!read(DATA).unwrap().1);
        assert!(read(b"").unwrap().1);
        let guard = lock(dir, &slot.with_extension("lock"), until, WAIT).unwrap().unwrap();
        assert!(lock(dir, &slot.with_extension("lock"), Instant::now(), SEED_WAIT).unwrap().is_none());
        let other = lock(dir, &dir.path.join("different.lock"), until, WAIT).unwrap().unwrap();
        drop((guard, other));
        drop(cache);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn saved_versions_of_one_place_share_entries_but_accounts_and_places_do_not() {
        let (root, _) = fixture();
        let until = Instant::now() + Duration::from_secs(3);
        let open = |name: &str, principal, place| Cache::new(&root.join(name), principal, place).unwrap();
        let hit = |cache: &Cache| cache.content(1, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1;
        assert!(!hit(&open("game-saved-v1.rbxl", 11, Some(5))));
        assert!(hit(&open("game-saved-v2.rbxl", 11, Some(5))));
        assert!(hit(&open("renamed.rbxl", 11, Some(5))));
        // The file name never stands in for the place the host named.
        assert!(!hit(&open("game-saved-v2.rbxl", 11, None)));
        assert!(hit(&open("game-saved-v3.rbxl", 11, None)));
        assert!(!hit(&open("game-saved-v2.rbxl", 12, Some(5))));
        assert!(!hit(&open("game-saved-v2.rbxl", 11, Some(6))));
        // The signed query is not part of an entry: only the content name is.
        let cache = open("game-saved-v9.rbxl", 11, Some(5));
        assert!(!cache.content(1, Kind::Sound, "b", until, || Ok(DATA.to_vec())).unwrap().1);
        assert_eq!(cache.key(1, Kind::Sound, "a"), open("other.rbxl", 11, Some(5)).key(1, Kind::Sound, "a"));
        drop(cache);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn files_of_one_workspace_and_account_share_entries_but_never_grants() {
        let (root, first) = fixture();
        fs::write(root.join("studio-workflow.json"), "{}").unwrap();
        let until = Instant::now() + Duration::from_secs(3);
        let hit = |cache: &Cache| cache.content(1, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1;
        assert!(!hit(&first));
        let folder = root.join("styles/_test");
        fs::create_dir_all(&folder).unwrap();
        let variant = Cache::new(&folder.join("test.rbxl"), 11, None).unwrap();
        assert!(hit(&variant));
        assert!(first.permission_scope().is_some() && variant.permission_scope().is_some());
        assert_ne!(first.permission_scope(), variant.permission_scope());
        let account = Cache::new(&folder.join("test.rbxl"), 12, None).unwrap();
        assert!(!hit(&account));
        let (other_root, other) = fixture();
        assert_ne!(first.key(1, Kind::Sound, "a"), other.key(1, Kind::Sound, "a"));
        assert!(!hit(&other));
        drop((first, variant, account, other));
        fs::remove_dir_all(root).unwrap();
        fs::remove_dir_all(other_root).unwrap();
    }

    #[test]
    fn two_files_that_want_one_asset_at_once_wait_for_one_download() {
        let (root, first) = fixture();
        let second = Cache::new(&root.join("variant.rbxl"), 11, None).unwrap();
        let until = Instant::now() + Duration::from_secs(10);
        let (begin, begun) = std::sync::mpsc::channel();
        std::thread::scope(|threads| {
            let owner = threads.spawn(|| first.content(1, Kind::Sound, "a", until, || {
                begin.send(()).unwrap();
                std::thread::sleep(Duration::from_millis(100));
                Ok(DATA.to_vec())
            }));
            begun.recv_timeout(Duration::from_secs(10)).unwrap();
            assert_eq!(second.content(1, Kind::Sound, "a", until, || unreachable!()), Ok((DATA.to_vec(), true)));
            assert_eq!(owner.join().unwrap(), Ok((DATA.to_vec(), false)));
        });
        drop((first, second));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn every_slot_count_keeps_the_probes_of_a_key_under_one_lock() {
        assert_eq!(TIERS[5], (16 * 1024 * 1024, 2 * LOCKS));
        assert!(TIERS[..5].iter().all(|&(limit, _)| limit <= MAX_BYTES));
        for (limit, count) in TIERS {
            assert!(count % LOCKS == 0 && count <= usize::from(u16::MAX) + 1 && limit <= LARGE_BYTES);
        }
        assert!(TIERS.iter().map(|tier| tier.1).sum::<usize>() >= 16384);
    }

    #[test]
    fn trimming_accepts_only_exact_slot_names_within_their_tier() {
        use std::ffi::OsStr;
        for (tier, &(_, count)) in TIERS.iter().enumerate() {
            for number in [0, count - 1, count] {
                let name = format!("{tier}-{number:04x}.bin");
                assert_eq!(slot_id(OsStr::new(&name)), (number < count).then_some((tier, number)));
            }
        }
        for name in ["0-000A.bin", "00-000a.bin", "0-00a.bin", "0-+00a.bin", "0-000a.tmp", "0-000a.bin.bin",
                     "6-0000.bin", "0-0000.BIN", "0-0000.bin ", "http.pause", "01.lock"] {
            assert_eq!(slot_id(OsStr::new(name)), None, "{name}");
        }
    }

    #[test]
    fn only_recorded_http_401_and_403_refusals_are_forgotten() {
        let root = crate::scratch().unwrap();
        #[cfg(unix)]
        let root = root.canonicalize().unwrap();
        let folder = root.join("textures");
        fs::create_dir(&folder).unwrap();
        for (name, text) in [
            ("1.fail", "http 403"), ("2.fail", "HTTP 401\n"), ("3.fail", "http 403\nplace-context 77"),
            ("4.fail", "http 404"), ("5.fail", "bad mesh"), ("6.fail", "http 403\nsecond line"),
            ("7.img", "http 403"), ("name.fail", "http 403"), ("8.fail", ""), ("9.clipfail", "http 403"),
        ] {
            fs::write(folder.join(name), text).unwrap();
        }
        fs::write(root.join("10.fail"), "http 403").unwrap();
        fs::write(folder.join("11.fail"), "http 403 ".repeat(40)).unwrap();
        assert_eq!(forget_denials(&root), 3);
        let mut left: Vec<_> = fs::read_dir(&folder).unwrap().map(|e| e.unwrap().file_name().into_string().unwrap()).collect();
        left.sort();
        assert_eq!(left, ["11.fail", "4.fail", "5.fail", "6.fail", "7.img", "8.fail", "9.clipfail", "name.fail"]);
        assert!(root.join("10.fail").exists());
        for name in ["0.fail", "9223372036854775808.fail"] {
            fs::write(folder.join(name), "http 403").unwrap();
        }
        fs::write(folder.join("12.fail"), "http 403\nplace-context   ").unwrap();
        assert_eq!(forget_denials(&root), 0);
        assert_eq!(forget_denials(&root.join("missing")), 0);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn refresh_downloads_again_once_and_off_keeps_nothing() {
        const OTHER: &[u8] = b"OggS other media payload";
        let (root, cache) = fixture();
        let file = root.join("local.rbxl");
        let until = Instant::now() + Duration::from_secs(3);
        let fetched = |cache: &Cache, data: &[u8]| cache.content(1, Kind::Sound, "a", until, || Ok(data.to_vec())).unwrap();
        assert!(!fetched(&cache, DATA).1);
        assert!(cache.keeps() && cache.label() == "use");
        drop(cache);
        let fresh = Cache::new(&file, 11, None).unwrap().with(Policy::Refresh);
        // What was stored is not read. What this request stores is.
        assert_eq!(fetched(&fresh, OTHER), (OTHER.to_vec(), false));
        assert_eq!(fetched(&fresh, DATA), (OTHER.to_vec(), true));
        assert_eq!(fresh.label(), "refresh");
        drop(fresh);
        let reader = Cache::new(&file, 11, None).unwrap();
        assert_eq!(fetched(&reader, DATA), (OTHER.to_vec(), true));
        drop(reader);
        let off = Cache::new(&file, 11, None).unwrap().with(Policy::Off);
        assert!(!off.keeps() && off.label() == "off" && off.trim() == 0);
        assert_eq!(fetched(&off, DATA), (DATA.to_vec(), false));
        assert_eq!(fetched(&off, DATA), (DATA.to_vec(), false));
        drop(off);
        assert_eq!(fetched(&Cache::new(&file, 11, None).unwrap(), DATA), (OTHER.to_vec(), true));
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn refresh_across_size_tiers_updates_new_readers_and_existing_hints() {
        let (root, reader) = fixture();
        let file = root.join("local.rbxl");
        let until = Instant::now() + Duration::from_secs(3);
        let mut large = DATA.to_vec();
        large.resize(TIERS[0].0 + 1, 0);
        assert!(!reader.content(1, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1);
        for bytes in [large.as_slice(), DATA] {
            let fresh = Cache::new(&file, 11, None).unwrap().with(Policy::Refresh);
            assert_eq!(fresh.content(1, Kind::Sound, "a", until, || Ok(bytes.to_vec())), Ok((bytes.to_vec(), false)));
            let other = Cache::new(&file, 11, None).unwrap();
            for cache in [&reader, &other, &fresh] {
                assert_eq!(cache.content(1, Kind::Sound, "a", until, || unreachable!()), Ok((bytes.to_vec(), true)));
            }
        }
        drop(reader);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn refresh_only_retires_matching_copies_after_a_successful_publication() {
        let (root, cache) = fixture();
        let fresh = cache.with(Policy::Refresh);
        let dir = fresh.dir.as_ref().unwrap();
        let key = fresh.key(1, Kind::Sound, "a");
        let index = usize::from(u16::from_le_bytes([key.as_bytes()[0], key.as_bytes()[1]]));
        let slot = |n: usize| dir.slot(0, (index + n * LOCKS) % TIERS[0].1);
        let until = Instant::now() + Duration::from_secs(3);
        let mut large = DATA.to_vec();
        large.resize(TIERS[0].0 + 1, 0);
        for n in 0..3 {
            publish(dir, &slot(n), key, DATA).unwrap();
        }
        fs::write(slot(3), b"short").unwrap();
        let tmp = dir.slot(1, index % TIERS[1].1).with_extension("tmp");
        fs::create_dir(&tmp).unwrap();
        assert_eq!(fresh.content(1, Kind::Sound, "a", until, || Ok(large.clone())), Err(UNSAFE));
        for n in 0..3 {
            assert_eq!(fs::read(slot(n)).unwrap(), entry_bytes(key));
        }
        fs::remove_dir(tmp).unwrap();
        let other = fresh.key(2, Kind::Sound, "a");
        assert_eq!(fresh.content(1, Kind::Sound, "a", until, || {
            publish(dir, &slot(2), other, DATA)?;
            Ok(large.clone())
        }), Ok((large, false)));
        assert!(!slot(0).exists() && !slot(1).exists());
        assert_eq!(fs::read(slot(2)).unwrap(), entry_bytes(other));
        assert_eq!(fs::read(slot(3)).unwrap(), b"short");
        drop(fresh);
        fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_folder_is_brought_back_under_its_size_by_removing_what_was_stored_first() {
        let (root, mut cache) = fixture();
        let until = Instant::now() + Duration::from_secs(3);
        for id in 1..=3 {
            assert!(!cache.content(id, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1);
            std::thread::sleep(Duration::from_millis(40));
        }
        assert_eq!(cache.trim(), 0);
        // Room for two entries: a 64-byte header and the payload each.
        cache.limit = 2 * (64 + DATA.len() as u64);
        assert_eq!(cache.trim(), 1);
        assert_eq!(cache.trim(), 0);
        let hit = |id: u64| cache.content(id, Kind::Sound, "a", until, || Ok(DATA.to_vec())).unwrap().1;
        assert_eq!((hit(2), hit(3), hit(1)), (true, true, false));
        // Locks and unfinished writes are not entries, and stay.
        let folder = cache.dir.as_ref().unwrap().path.clone();
        fs::write(folder.join("0-ffff.tmp"), [0u8; 4096]).unwrap();
        cache.limit = 0;
        assert_eq!(cache.trim(), 3);
        assert!(folder.join("0-ffff.tmp").exists());
        assert!(fs::read_dir(&folder).unwrap().flatten().any(|entry| entry.path().extension().is_some_and(|kind| kind == "lock")));
        drop(cache);
        fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn symlink_and_hardlink_cache_entries_are_refused() {
        let (root, cache) = fixture();
        let dir = cache.dir.as_ref().unwrap();
        let target = root.join("other");
        fs::write(&target, DATA).unwrap();
        let public = root.join("public");
        fs::create_dir_all(public.join("textures")).unwrap();
        let denied = public.join("textures/1.fail");
        fs::write(&denied, "http 403").unwrap();
        let link = root.join("redirected");
        std::os::unix::fs::symlink(&public, &link).unwrap();
        assert_eq!(forget_denials(&link), 0);
        assert!(denied.exists());
        let entry = dir.path.join("00.bin");
        std::os::unix::fs::symlink(&target, &entry).unwrap();
        assert_eq!(regular(&entry), Err(UNSAFE));
        fs::remove_file(&entry).unwrap();
        fs::hard_link(&target, &entry).unwrap();
        assert_eq!(regular(&entry), Err(UNSAFE));
        assert_eq!(fs::read(target).unwrap(), DATA);
        fs::remove_dir_all(root).unwrap();
    }
}
