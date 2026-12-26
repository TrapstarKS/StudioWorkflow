//! A binary place or model, read by columns. The file stays compressed in memory: the tree and the names
//! are decoded when it opens, and one property of one class when something asks for it.
use super::tree::{Id, Tree};
use rbx_dom_weak::types::{
    Attributes, Axes, BinaryString, BrickColor, CFrame, Color3, Color3uint8, ColorSequence, ColorSequenceKeypoint, Content,
    ContentId, CustomPhysicalProperties, Enum, Faces, Font, FontStyle, FontWeight, MaterialColors, Matrix3, NetAssetRef,
    NumberRange, NumberSequence, NumberSequenceKeypoint, PhysicalProperties, Ray, Rect, Ref, SecurityCapabilities,
    SharedString, Tags, UDim, UDim2, UniqueId, Variant, VariantType, Vector2, Vector3, Vector3int16,
};
use rbx_reflection::{ClassDescriptor, PropertyKind, PropertyMigration, PropertySerialization, ReflectionDatabase};
use std::cell::{Cell, OnceCell, RefCell};
use std::collections::{BTreeMap, HashMap};
use std::rc::Rc;
use std::sync::{Arc, Mutex};
use std::sync::atomic::{AtomicUsize, Ordering};

const HEADER: &[u8] = b"<roblox!\x89\xff\r\n\x1a\n\0\0";
const ZSTD: &[u8] = &[0x28, 0xb5, 0x2f, 0xfd];
const MAX_BLOCK: usize = 512 << 20;
// Aggregate across all threads opening the tree and names.
const MAX_TREE: usize = 512 << 20;
pub const MAX_FILE: usize = 1 << 30;
const PREFIX: usize = 192;
const WORKERS: usize = 4;
const KEPT_BYTES: usize = 128 << 20;
const NONE: u32 = u32::MAX;

#[derive(Debug)]
pub enum Refusal {
    /// Cut short, or a size that cannot be true. No other reader may try it.
    Broken(&'static str),
    /// Whole, but not as this reader knows the format. rbx_binary decides.
    Unusual,
}

type Outcome<T> = Result<T, Refusal>;

fn database() -> &'static ReflectionDatabase<'static> {
    rbx_reflection_database::get().unwrap_or_else(|_| rbx_reflection_database::get_bundled())
}

struct Cursor<'a> {
    data: &'a [u8],
    at: usize,
}

impl<'a> Cursor<'a> {
    fn bytes(&mut self, count: usize) -> Option<&'a [u8]> {
        let found = self.data.get(self.at..self.at.checked_add(count)?)?;
        self.at += count;
        Some(found)
    }
    fn array<const N: usize>(&mut self) -> Option<[u8; N]> {
        self.bytes(N)?.try_into().ok()
    }
    fn u8(&mut self) -> Option<u8> {
        self.array::<1>().map(|[byte]| byte)
    }
    fn u16(&mut self) -> Option<u16> {
        self.array().map(u16::from_le_bytes)
    }
    fn u32(&mut self) -> Option<u32> {
        self.array().map(u32::from_le_bytes)
    }
    fn f32(&mut self) -> Option<f32> {
        self.array().map(f32::from_le_bytes)
    }
    fn vector3(&mut self) -> Option<Vector3> {
        Some(Vector3::new(self.f32()?, self.f32()?, self.f32()?))
    }
    fn blob(&mut self) -> Option<&'a [u8]> {
        let length = self.u32()? as usize;
        self.bytes(length)
    }
    fn text(&mut self) -> Option<&'a str> {
        std::str::from_utf8(self.blob()?).ok()
    }
    fn offsets(&mut self, rows: usize, step: impl Fn(&mut Self) -> Option<()>) -> Option<Vec<u32>> {
        // No variable-size value is smaller than a byte.
        if rows > self.data.len().checked_sub(self.at)? {
            return None;
        }
        let mut starts = Vec::with_capacity(rows);
        for _ in 0..rows {
            starts.push(self.at as u32);
            step(self)?;
        }
        Some(starts)
    }
}

/// One value of an array whose bytes are split into planes, the most significant first.
fn word(data: &[u8], base: usize, rows: usize, row: usize) -> u32 {
    u32::from_be_bytes(std::array::from_fn(|plane| data[base + plane * rows + row]))
}

fn signed(value: u32) -> i32 {
    (value >> 1) as i32 ^ -((value & 1) as i32)
}

/// Referents are stored as the difference from the one before.
fn referents(data: &[u8], base: usize, rows: usize) -> impl Iterator<Item = i32> + '_ {
    let mut last = 0i32;
    (0..rows).map(move |row| {
        last = last.wrapping_add(signed(word(data, base, rows, row)));
        last
    })
}

struct Block {
    name: [u8; 4],
    at: usize,
    stored: usize,
    size: usize,
    packed: bool,
}

fn blocks(file: &[u8]) -> Outcome<Vec<Block>> {
    const SHORT: Refusal = Refusal::Broken("the file is cut short");
    let mut cursor = Cursor { data: file, at: 32 };
    let mut found = Vec::new();
    loop {
        let name = cursor.array().ok_or(SHORT)?;
        let packed = cursor.u32().ok_or(SHORT)? as usize;
        let size = cursor.u32().ok_or(SHORT)? as usize;
        cursor.u32().ok_or(SHORT)?;
        if size > MAX_BLOCK {
            return Err(Refusal::Broken("a block claims to be larger than any place"));
        }
        let stored = if packed == 0 { size } else { packed };
        let at = cursor.at;
        let data = cursor.bytes(stored).ok_or(SHORT)?;
        // LZ4 cannot say more than 255 bytes with one
        if packed != 0 && !data.starts_with(ZSTD) && size > stored.saturating_mul(255) + 64 {
            return Err(Refusal::Broken("a block claims more than it can hold"));
        }
        if &name == b"END\0" {
            return Ok(found);
        }
        found.push(Block { name, at, stored, size, packed: packed != 0 });
    }
}

/// Raw blocks can share the file even after the column enters the cache.
enum BlockData {
    Raw(Arc<Vec<u8>>, std::ops::Range<usize>),
    Decoded(Vec<u8>),
}

impl std::ops::Deref for BlockData {
    type Target = [u8];

    fn deref(&self) -> &[u8] {
        match self {
            Self::Raw(file, range) => &file[range.clone()],
            Self::Decoded(data) => data,
        }
    }
}

fn unpack(file: &Arc<Vec<u8>>, block: &Block) -> Option<BlockData> {
    if !block.packed {
        return (block.stored == block.size).then(|| BlockData::Raw(file.clone(), block.at..block.at + block.stored));
    }
    let data = &file[block.at..block.at + block.stored];
    let whole = if data.starts_with(ZSTD) {
        zstd::bulk::decompress(data, block.size).ok()?
    } else {
        lz4_flex::block::decompress(data, block.size).ok()?
    };
    (whole.len() == block.size).then_some(BlockData::Decoded(whole))
}

fn unpack_start<'a>(file: &'a [u8], block: &Block, buffer: &'a mut [u8; PREFIX]) -> Option<&'a [u8]> {
    use std::io::Read;
    let data = &file[block.at..block.at + block.stored];
    let want = PREFIX.min(block.size);
    if !block.packed {
        return data.get(..want);
    }
    let start = &mut buffer[..want];
    if data.starts_with(ZSTD) {
        zstd::stream::read::Decoder::with_buffer(data).ok()?.read_exact(start).ok()?;
    } else {
        lz4_start(data, start)?;
    }
    Some(start)
}

fn lz4_start(data: &[u8], start: &mut [u8]) -> Option<()> {
    fn length(cursor: &mut Cursor, nibble: u8) -> Option<usize> {
        let mut total = nibble as usize;
        if nibble == 15 {
            loop {
                let more = cursor.u8()?;
                total += more as usize;
                if more != 255 {
                    break;
                }
            }
        }
        Some(total)
    }
    let mut cursor = Cursor { data, at: 0 };
    let mut used = 0;
    while used < start.len() {
        let token = cursor.u8()?;
        let literals = length(&mut cursor, token >> 4)?;
        let taken = cursor.bytes(literals)?;
        let count = literals.min(start.len() - used);
        start[used..used + count].copy_from_slice(&taken[..count]);
        used += count;
        if used == start.len() {
            break;
        }
        let back = cursor.u16()? as usize;
        let from = used.checked_sub(back).filter(|_| back > 0)?;
        for at in from..from + (length(&mut cursor, token & 15)? + 4).min(start.len() - used) {
            start[used] = start[at];
            used += 1;
        }
    }
    Some(())
}

fn each<T: Send>(count: usize, bytes: usize, work: impl Fn(usize) -> Option<T> + Sync) -> Vec<Option<T>> {
    let workers = if count < 2 || bytes < 1 << 20 {
        1
    } else {
        std::thread::available_parallelism().map_or(1, usize::from).min(WORKERS).min(count)
    };
    if workers < 2 {
        return (0..count).map(work).collect();
    }
    // Claim short runs of disjoint output slots. A single large block can outweigh many headers.
    let batch = (count / workers / 4).clamp(1, 8);
    let mut done = Vec::with_capacity(count);
    done.resize_with(count, || None);
    let runs = Mutex::new(done.chunks_mut(batch).enumerate());
    std::thread::scope(|scope| {
        let run = || loop {
            let Some((number, slots)) = runs.lock().expect("a reader thread panicked").next() else { break };
            for (offset, slot) in slots.iter_mut().enumerate() {
                *slot = work(number * batch + offset);
            }
        };
        for _ in 1..workers {
            scope.spawn(run);
        }
        run();
    });
    drop(runs);
    done
}

enum Part {
    Skipped,
    Whole(BlockData),
    /// class, property, type byte, where the values start, and the block when it holds the names
    Property(u32, String, Option<u8>, usize, Option<BlockData>),
}

fn open_whole(file: &Arc<Vec<u8>>, block: &Block, spent: &AtomicUsize) -> Option<BlockData> {
    if spent.fetch_add(block.size, Ordering::Relaxed) + block.size > MAX_TREE {
        return None;
    }
    unpack(file, block)
}

fn part(file: &Arc<Vec<u8>>, block: &Block, spent: &AtomicUsize) -> Option<Part> {
    match &block.name {
        b"INST" | b"PRNT" => open_whole(file, block, spent).map(Part::Whole),
        b"PROP" => {
            let mut buffer = [0; PREFIX];
            let mut start = unpack_start(file, block, &mut buffer)?;
            let extended;
            if start.len() < block.size && (Cursor { data: start, at: 4 }).u32()? as usize > start.len() - 9 {
                extended = open_whole(file, block, spent)?;
                start = &extended;
            }
            let mut cursor = Cursor { data: start, at: 0 };
            let class = cursor.u32()?;
            let name = cursor.text()?.to_string();
            let kind = cursor.u8();
            let at = cursor.at;
            let whole = if name == "Name" { Some(open_whole(file, block, spent)?) } else { None };
            Some(Part::Property(class, name, kind, at, whole))
        }
        _ => Some(Part::Skipped),
    }
}

mod kind {
    pub const STRING: u8 = 0x01;
    pub const BOOL: u8 = 0x02;
    pub const INT32: u8 = 0x03;
    pub const FLOAT32: u8 = 0x04;
    pub const FLOAT64: u8 = 0x05;
    pub const UDIM: u8 = 0x06;
    pub const UDIM2: u8 = 0x07;
    pub const RAY: u8 = 0x08;
    pub const FACES: u8 = 0x09;
    pub const AXES: u8 = 0x0A;
    pub const BRICK_COLOR: u8 = 0x0B;
    pub const COLOR3: u8 = 0x0C;
    pub const VECTOR2: u8 = 0x0D;
    pub const VECTOR3: u8 = 0x0E;
    pub const CFRAME: u8 = 0x10;
    pub const ENUM: u8 = 0x12;
    pub const REF: u8 = 0x13;
    pub const VECTOR3INT16: u8 = 0x14;
    pub const NUMBER_SEQUENCE: u8 = 0x15;
    pub const COLOR_SEQUENCE: u8 = 0x16;
    pub const NUMBER_RANGE: u8 = 0x17;
    pub const RECT: u8 = 0x18;
    pub const PHYSICAL: u8 = 0x19;
    pub const COLOR3UINT8: u8 = 0x1A;
    pub const INT64: u8 = 0x1B;
    pub const SHARED_STRING: u8 = 0x1C;
    pub const OPTIONAL_CFRAME: u8 = 0x1E;
    pub const UNIQUE_ID: u8 = 0x1F;
    pub const FONT: u8 = 0x20;
    pub const CAPABILITIES: u8 = 0x21;
    pub const CONTENT: u8 = 0x22;
}

/// What a type byte becomes for a property that the database does not know. None: rbx_binary skips it too.
fn default_type(kind: u8) -> Option<VariantType> {
    Some(match kind {
        kind::STRING => VariantType::BinaryString,
        kind::BOOL => VariantType::Bool,
        kind::INT32 => VariantType::Int32,
        kind::FLOAT32 => VariantType::Float32,
        kind::FLOAT64 => VariantType::Float64,
        kind::UDIM => VariantType::UDim,
        kind::UDIM2 => VariantType::UDim2,
        kind::RAY => VariantType::Ray,
        kind::FACES => VariantType::Faces,
        kind::AXES => VariantType::Axes,
        kind::BRICK_COLOR => VariantType::BrickColor,
        kind::COLOR3 | kind::COLOR3UINT8 => VariantType::Color3,
        kind::VECTOR2 => VariantType::Vector2,
        kind::VECTOR3 => VariantType::Vector3,
        kind::CFRAME => VariantType::CFrame,
        kind::ENUM => VariantType::Enum,
        kind::REF => VariantType::Ref,
        kind::VECTOR3INT16 => VariantType::Vector3int16,
        kind::NUMBER_SEQUENCE => VariantType::NumberSequence,
        kind::COLOR_SEQUENCE => VariantType::ColorSequence,
        kind::NUMBER_RANGE => VariantType::NumberRange,
        kind::RECT => VariantType::Rect,
        kind::PHYSICAL => VariantType::PhysicalProperties,
        kind::INT64 => VariantType::Int64,
        kind::SHARED_STRING => VariantType::SharedString,
        kind::OPTIONAL_CFRAME => VariantType::OptionalCFrame,
        kind::UNIQUE_ID => VariantType::UniqueId,
        kind::FONT => VariantType::Font,
        kind::CAPABILITIES => VariantType::SecurityCapabilities,
        kind::CONTENT => VariantType::Content,
        _ => return None,
    })
}

fn fits(kind: u8, wanted: VariantType) -> bool {
    use VariantType as T;
    default_type(kind) == Some(wanted) || match kind {
        kind::STRING => matches!(wanted, T::String | T::ContentId | T::Tags | T::Attributes | T::MaterialColors),
        kind::INT32 => wanted == T::Int64,
        kind::FLOAT64 => wanted == T::Float32,
        kind::SHARED_STRING => matches!(wanted, T::NetAssetRef | T::Tags),
        _ => false,
    }
}

type Migration = &'static PropertyMigration<'static>;

/// The name and type rbx_binary gives a property, or None for one that it leaves out.
fn canonical(class: Option<&'static ClassDescriptor<'static>>, name: String, kind: u8) -> Option<(String, VariantType, Option<Migration>)> {
    let known = class.and_then(|class| {
        let (owner, found) = database().superclasses_iter(class).find_map(|c| Some((c, c.properties.get(name.as_str())?)))?;
        match &found.kind {
            PropertyKind::Canonical { serialization } => Some((found, serialization)),
            PropertyKind::Alias { alias_for } => {
                let target = owner.properties.get(*alias_for)?;
                match &target.kind {
                    PropertyKind::Canonical { serialization } => Some((target, serialization)),
                    _ => None,
                }
            }
            _ => None,
        }
    });
    match known {
        Some((_, PropertySerialization::DoesNotSerialize)) => None,
        Some((found, serialization)) => {
            let migration = match serialization {
                PropertySerialization::Migrate(migration) => Some(migration),
                _ => None,
            };
            let name = if found.name == name.as_str() { name } else { found.name.to_string() };
            Some((name, found.data_type.ty(), migration))
        }
        None => Some((name, default_type(kind)?, None)),
    }
}

#[derive(Clone, Copy)]
struct Source {
    block: usize,
    at: usize,
    kind: u8,
    wanted: VariantType,
    migration: Option<Migration>,
}

fn may_be(sources: &[Source], types: &[VariantType]) -> bool {
    use VariantType as T;
    sources.iter().any(|source| {
        if source.migration.is_some() || types.contains(&source.wanted) {
            return true;
        }
        match (source.kind, source.wanted) {
            (kind::COLOR3UINT8, _) => types.contains(&T::Color3uint8),
            (kind::FLOAT64, _) => types.contains(&T::Float64),
            (kind::STRING, T::Attributes | T::MaterialColors) => types.contains(&T::BinaryString),
            _ => false,
        }
    })
}

struct Class {
    name: String,
    has_names: bool,
    descriptor: Option<&'static ClassDescriptor<'static>>,
    first: usize,
    rows: usize,
    stored: BTreeMap<String, Vec<Source>>,
}

impl Class {
    // A value under its own name replaces what came before. One made from an old property only fills a gap.
    fn add(&mut self, name: String, source: Source) {
        let sources = self.stored.entry(name).or_default();
        if source.migration.is_none() {
            sources.clear();
        } else if sources.iter().any(|other| other.migration.is_none()) {
            return;
        }
        sources.push(source);
    }
}

#[derive(Default)]
struct Referents {
    dense: Vec<u32>,
    sparse: HashMap<i32, u32>,
}

impl Referents {
    fn new(all: &[i32]) -> Outcome<Self> {
        let top = all.iter().copied().max().unwrap_or(0);
        let mut found = Self::default();
        if all.iter().all(|referent| *referent >= 0) && (top as usize) < all.len() * 8 + 1024 {
            found.dense = vec![NONE; top as usize + 1];
            for (id, referent) in all.iter().enumerate() {
                if std::mem::replace(&mut found.dense[*referent as usize], id as u32) != NONE {
                    return Err(Refusal::Unusual);
                }
            }
        } else {
            for (id, referent) in all.iter().enumerate() {
                if found.sparse.insert(*referent, id as u32).is_some() {
                    return Err(Refusal::Unusual);
                }
            }
        }
        Ok(found)
    }

    fn id(&self, referent: i32) -> u32 {
        let dense = usize::try_from(referent).ok().and_then(|at| self.dense.get(at));
        dense.or_else(|| self.sparse.get(&referent)).copied().unwrap_or(NONE)
    }
}

/// The values of one property for every instance of a class, still as the file has them.
struct Column {
    data: BlockData,
    rows: usize,
    // the first value, or for a CFrame its first position
    at: usize,
    // where each value starts when they differ in size; the Id of each reference
    marks: Vec<u32>,
    // the type of each Content
    tags: Vec<u8>,
}

impl Column {
    fn new(data: BlockData, source: &Source, rows: usize, ids: &Referents) -> Option<Self> {
        let mut marks = Vec::new();
        let mut tags = Vec::new();
        let mut cursor = Cursor { data: &data, at: source.at };
        let mut at = source.at;
        let rotation = |cursor: &mut Cursor| match cursor.u8()? {
            0 => cursor.bytes(36).map(|_| ()),
            id => Matrix3::from_basic_rotation_id(id).ok().map(|_| ()),
        };
        let keypoints = |cursor: &mut Cursor, size: usize| {
            let count = cursor.u32()? as usize;
            cursor.bytes(count.checked_mul(size)?).map(|_| ())
        };
        let fixed = match source.kind {
            kind::STRING => {
                marks = cursor.offsets(rows, |c| c.blob().map(|_| ()))?;
                0
            }
            kind::FONT => {
                marks = cursor.offsets(rows, |c| c.blob().and_then(|_| c.bytes(3)).and_then(|_| c.blob()).map(|_| ()))?;
                0
            }
            kind::NUMBER_SEQUENCE => {
                marks = cursor.offsets(rows, |c| keypoints(c, 12))?;
                0
            }
            kind::COLOR_SEQUENCE => {
                marks = cursor.offsets(rows, |c| keypoints(c, 20))?;
                0
            }
            kind::PHYSICAL => {
                marks = cursor.offsets(rows, |c| match c.u8()? {
                    0b00 | 0b10 => Some(()),
                    0b01 => c.bytes(20).map(|_| ()),
                    0b11 => c.bytes(24).map(|_| ()),
                    _ => None,
                })?;
                0
            }
            kind::CFRAME => {
                marks = cursor.offsets(rows, rotation)?;
                at = cursor.at;
                12
            }
            kind::OPTIONAL_CFRAME => {
                (cursor.u8()? == kind::CFRAME).then_some(())?;
                marks = cursor.offsets(rows, rotation)?;
                at = cursor.at;
                cursor.bytes(rows.checked_mul(12)?)?;
                (cursor.u8()? == kind::BOOL).then_some(())?;
                cursor.bytes(rows)?;
                cursor.at = at;
                12
            }
            kind::REF => {
                cursor.bytes(rows.checked_mul(4)?)?;
                marks = referents(&data, at, rows).map(|referent| ids.id(referent)).collect();
                // The ids are the entire column once the deltas are resolved.
                return Some(Self { data: BlockData::Decoded(Vec::new()), rows, at: 0, marks, tags });
            }
            kind::CONTENT => {
                cursor.bytes(rows.checked_mul(4)?)?;
                let count = cursor.u32()? as usize;
                let mut uris = Vec::new();
                for _ in 0..count {
                    if uris.len() < rows {
                        uris.push(cursor.at as u32);
                    }
                    cursor.text()?;
                }
                let count = cursor.u32()? as usize;
                let base = cursor.at;
                cursor.bytes(count.checked_mul(4)?)?;
                let mut objects = referents(&data, base, count).map(|referent| ids.id(referent));
                // only Roblox reads the external ones that follow
                cursor.u32()?;
                let mut uris = uris.into_iter();
                tags.reserve_exact(rows);
                marks.reserve_exact(rows);
                for row in 0..rows {
                    let (tag, mark) = match signed(word(&data, at, rows, row)) {
                        0 => (0, NONE),
                        1 => (1, uris.next()?),
                        2 => (2, objects.next()?),
                        _ => return None,
                    };
                    tags.push(tag);
                    marks.push(mark);
                }
                0
            }
            kind::BOOL | kind::FACES | kind::AXES => 1,
            kind::COLOR3UINT8 => 3,
            kind::INT32 | kind::FLOAT32 | kind::BRICK_COLOR | kind::ENUM | kind::SHARED_STRING => 4,
            kind::FLOAT64 if source.wanted == VariantType::Float32 => 4,
            kind::VECTOR3INT16 => 6,
            kind::FLOAT64 | kind::UDIM | kind::VECTOR2 | kind::NUMBER_RANGE | kind::INT64 | kind::CAPABILITIES => 8,
            kind::COLOR3 | kind::VECTOR3 => 12,
            kind::UDIM2 | kind::RECT | kind::UNIQUE_ID => 16,
            kind::RAY => 24,
            _ => return None,
        };
        cursor.bytes(rows.checked_mul(fixed)?)?;
        Some(Self { data, rows, at, marks, tags })
    }

    fn bytes(&self) -> usize {
        let decoded = match &self.data {
            BlockData::Raw(..) => 0,
            BlockData::Decoded(data) => data.capacity(),
        };
        decoded + self.marks.capacity() * 4 + self.tags.capacity()
    }

    /// `array` counts the arrays of 4-byte values before this one.
    fn u32(&self, array: usize, row: usize) -> u32 {
        word(&self.data, self.at + array * 4 * self.rows, self.rows, row)
    }
    fn i32(&self, array: usize, row: usize) -> i32 {
        signed(self.u32(array, row))
    }
    fn f32(&self, array: usize, row: usize) -> f32 {
        f32::from_bits(self.u32(array, row).rotate_right(1))
    }
    fn i64(&self, row: usize) -> i64 {
        let value = u64::from_be_bytes(std::array::from_fn(|plane| self.data[self.at + plane * self.rows + row]));
        (value >> 1) as i64 ^ -((value & 1) as i64)
    }
    fn vector3(&self, row: usize) -> Vector3 {
        Vector3::new(self.f32(0, row), self.f32(1, row), self.f32(2, row))
    }
    /// A value of `size` bytes, or the one that the marks point at.
    fn cursor(&self, row: usize, size: usize) -> Cursor<'_> {
        Cursor { data: &self.data, at: self.marks.get(row).map_or(self.at + row * size, |mark| *mark as usize) }
    }

    fn cframe(&self, row: usize) -> Option<CFrame> {
        let mut cursor = self.cursor(row, 0);
        let rotation = match cursor.u8()? {
            0 => Matrix3::new(cursor.vector3()?, cursor.vector3()?, cursor.vector3()?),
            id => Matrix3::from_basic_rotation_id(id).ok()?,
        };
        Some(CFrame::new(self.vector3(row), rotation))
    }

    fn value(&self, source: &Source, row: usize, shared: impl Fn(u32) -> Option<SharedString>) -> Option<Variant> {
        Some(match source.kind {
            kind::STRING => {
                let blob = self.cursor(row, 0).blob()?;
                match source.wanted {
                    VariantType::String => Variant::String(String::from_utf8_lossy(blob).into_owned()),
                    VariantType::ContentId => ContentId::from(std::str::from_utf8(blob).ok()?).into(),
                    VariantType::Tags => Tags::decode(blob).ok()?.into(),
                    VariantType::Attributes => match Attributes::from_reader(blob) {
                        Ok(all) => all.into(),
                        Err(_) => BinaryString::from(blob.to_vec()).into(),
                    },
                    VariantType::MaterialColors => match MaterialColors::decode(blob) {
                        Ok(all) => all.into(),
                        Err(_) => BinaryString::from(blob.to_vec()).into(),
                    },
                    _ => BinaryString::from(blob.to_vec()).into(),
                }
            }
            kind::BOOL => Variant::Bool(self.cursor(row, 1).u8()? != 0),
            kind::INT32 if source.wanted == VariantType::Int64 => Variant::Int64(self.i32(0, row).into()),
            kind::INT32 => Variant::Int32(self.i32(0, row)),
            kind::FLOAT32 => Variant::Float32(self.f32(0, row)),
            kind::FLOAT64 if source.wanted == VariantType::Float32 => Variant::Float64(self.f32(0, row).into()),
            kind::FLOAT64 => Variant::Float64(f64::from_le_bytes(self.cursor(row, 8).array()?)),
            kind::UDIM => UDim::new(self.f32(0, row), self.i32(1, row)).into(),
            kind::UDIM2 => {
                UDim2::new(UDim::new(self.f32(0, row), self.i32(2, row)), UDim::new(self.f32(1, row), self.i32(3, row))).into()
            }
            kind::RAY => {
                let mut cursor = self.cursor(row, 24);
                Ray::new(cursor.vector3()?, cursor.vector3()?).into()
            }
            kind::FACES => Faces::from_bits(self.cursor(row, 1).u8()?)?.into(),
            kind::AXES => Axes::from_bits(self.cursor(row, 1).u8()?)?.into(),
            kind::BRICK_COLOR => BrickColor::from_number(self.u32(0, row).try_into().ok()?)?.into(),
            kind::COLOR3 => Color3::new(self.f32(0, row), self.f32(1, row), self.f32(2, row)).into(),
            kind::VECTOR2 => Vector2::new(self.f32(0, row), self.f32(1, row)).into(),
            kind::VECTOR3 => self.vector3(row).into(),
            kind::CFRAME => self.cframe(row)?.into(),
            kind::OPTIONAL_CFRAME => {
                let kept = self.data[self.at + self.rows * 12 + 1 + row] != 0;
                Variant::OptionalCFrame(if kept { Some(self.cframe(row)?) } else { None })
            }
            kind::ENUM => Enum::from_u32(self.u32(0, row)).into(),
            kind::REF => Variant::Ref(Ref::none()),
            kind::VECTOR3INT16 => {
                let mut cursor = self.cursor(row, 6);
                Vector3int16::new(cursor.u16()? as i16, cursor.u16()? as i16, cursor.u16()? as i16).into()
            }
            kind::NUMBER_SEQUENCE => {
                let mut cursor = self.cursor(row, 0);
                let points = (0..cursor.u32()?).map(|_| Some(NumberSequenceKeypoint::new(cursor.f32()?, cursor.f32()?, cursor.f32()?)));
                NumberSequence { keypoints: points.collect::<Option<_>>()? }.into()
            }
            kind::COLOR_SEQUENCE => {
                let mut cursor = self.cursor(row, 0);
                let points = (0..cursor.u32()?).map(|_| {
                    let time = cursor.f32()?;
                    let color = Color3::new(cursor.f32()?, cursor.f32()?, cursor.f32()?);
                    cursor.f32()?; // unused envelope
                    Some(ColorSequenceKeypoint::new(time, color))
                });
                ColorSequence { keypoints: points.collect::<Option<_>>()? }.into()
            }
            kind::NUMBER_RANGE => {
                let mut cursor = self.cursor(row, 8);
                NumberRange::new(cursor.f32()?, cursor.f32()?).into()
            }
            kind::RECT => {
                let [left, top, right, bottom] = std::array::from_fn(|array| self.f32(array, row));
                Rect::new(Vector2::new(left, top), Vector2::new(right, bottom)).into()
            }
            kind::PHYSICAL => {
                let mut cursor = self.cursor(row, 0);
                let custom = cursor.u8()?;
                if custom & 1 == 0 {
                    return Some(PhysicalProperties::Default.into());
                }
                let mut next = || cursor.f32();
                let (density, friction, elasticity) = (next()?, next()?, next()?);
                let (friction_weight, elasticity_weight) = (next()?, next()?);
                let absorption = if custom == 0b11 { next()? } else { 1.0 };
                let custom = CustomPhysicalProperties::new(density, friction, elasticity, friction_weight, elasticity_weight, absorption);
                PhysicalProperties::Custom(custom).into()
            }
            kind::COLOR3UINT8 => {
                let [r, g, b] = std::array::from_fn(|plane| self.data[self.at + plane * self.rows + row]);
                Color3uint8::new(r, g, b).into()
            }
            kind::INT64 => Variant::Int64(self.i64(row)),
            kind::SHARED_STRING => {
                let found = shared(self.u32(0, row))?;
                match source.wanted {
                    VariantType::NetAssetRef => NetAssetRef::from(found).into(),
                    VariantType::Tags => Tags::decode(found.data()).ok()?.into(),
                    _ => found.into(),
                }
            }
            kind::UNIQUE_ID => {
                let bytes: [u8; 16] = std::array::from_fn(|plane| self.data[self.at + plane * self.rows + row]);
                let mut cursor = Cursor { data: &bytes, at: 0 };
                let (index, time) = (cursor.u32()?.swap_bytes(), cursor.u32()?.swap_bytes());
                UniqueId::new(index, time, i64::from_be_bytes(cursor.array()?).rotate_right(1)).into()
            }
            kind::FONT => {
                let mut cursor = self.cursor(row, 0);
                let family = cursor.text()?.to_string();
                let weight = FontWeight::from_u16(cursor.u16()?).unwrap_or_default();
                let style = FontStyle::from_u8(cursor.u8()?).unwrap_or_default();
                let face = cursor.text()?;
                Font { family, weight, style, cached_face_id: (!face.is_empty()).then(|| face.to_string()) }.into()
            }
            kind::CAPABILITIES => SecurityCapabilities::from_bits(self.i64(row) as u64).into(),
            kind::CONTENT => match self.tags[row] {
                1 => Content::from_uri(self.cursor(row, 0).text()?).into(),
                2 if self.marks[row] != NONE => Content::from_referent(Ref::none()).into(),
                _ => Content::none().into(),
            },
            _ => return None,
        })
    }
}

struct Kept {
    columns: Vec<Option<(Rc<Column>, u64)>>,
    dropped: Vec<bool>,
    bytes: usize,
    limit: usize,
    clock: u64,
}

impl Kept {
    fn get(&mut self, block: usize) -> Option<Rc<Column>> {
        self.clock += 1;
        let (column, used) = self.columns[block].as_mut()?;
        *used = self.clock;
        Some(column.clone())
    }

    fn put(&mut self, block: usize, column: &Rc<Column>) {
        self.columns[block] = Some((column.clone(), self.clock));
        let bytes = column.bytes();
        if bytes == 0 {
            return;
        }
        self.bytes += bytes;
        // Avoid decoding the same working set for every row.
        if self.dropped[block] {
            self.limit += bytes;
        }
        while self.bytes > self.limit {
            let oldest = self.columns.iter().enumerate()
                .filter_map(|(at, kept)| {
                    let (column, used) = kept.as_ref()?;
                    (at != block && column.bytes() != 0).then_some((*used, at))
                }).min();
            let Some((_, at)) = oldest else { break };
            if let Some((column, _)) = self.columns[at].take() {
                self.bytes -= column.bytes();
                self.dropped[at] = true;
            }
        }
    }
}

pub struct Place {
    file: Arc<Vec<u8>>,
    blocks: Vec<Block>,
    classes: Vec<Class>,
    class_of: Vec<u32>,
    names: String,
    name_starts: Vec<u32>,
    parents: Vec<u32>,
    child_starts: Vec<u32>,
    children: Vec<Id>,
    roots: Vec<Id>,
    referents: Referents,
    shared: OnceCell<Option<Vec<SharedString>>>,
    kept: RefCell<Kept>,
    fault: Cell<Option<&'static str>>,
}

impl Place {
    pub fn open(file: Vec<u8>) -> Outcome<Self> {
        if file.len() < 32 || !file.starts_with(HEADER) || file[24..32] != [0; 8] {
            return Err(Refusal::Broken("the header is not one of a binary place or model"));
        }
        if file.len() > MAX_FILE {
            return Err(Refusal::Broken("the file is larger than any place"));
        }
        let mut counts = Cursor { data: &file, at: 16 };
        let (types, declared) = (counts.u32().unwrap_or(0) as usize, counts.u32().unwrap_or(0) as usize);
        let blocks = blocks(&file)?;
        // rbx_binary reserves room for every class and instance that the header declares
        if types > blocks.len() + (1 << 16) {
            return Err(Refusal::Broken("the header claims more classes than the file holds"));
        }
        if declared > blocks.iter().filter(|block| &block.name == b"INST").map(|block| block.size / 4).sum() {
            return Err(Refusal::Broken("the header claims more instances than the file holds"));
        }
        let file = Arc::new(file);
        let spent = AtomicUsize::new(0);
        let parts = each(blocks.len(), file.len(), |index| part(&file, &blocks[index], &spent));
        if spent.into_inner() > MAX_TREE {
            return Err(Refusal::Broken("the tree and the names claim to be larger than any place"));
        }
        let broken = || Refusal::Broken("a block does not hold what it says");

        let mut classes: Vec<Class> = Vec::new();
        let mut by_number: HashMap<u32, usize> = HashMap::new();
        let mut all: Vec<i32> = Vec::new();
        let mut named: Vec<Option<(BlockData, usize)>> = Vec::new();
        let mut parenting = Vec::new();
        for (index, part) in parts.into_iter().enumerate() {
            match part.ok_or_else(broken)? {
                Part::Skipped => {}
                Part::Whole(data) if &blocks[index].name == b"PRNT" => parenting.push(data),
                Part::Whole(data) => {
                    let mut cursor = Cursor { data: &data, at: 0 };
                    let mut head = || Some((cursor.u32()?, cursor.text()?, cursor.u8()?, cursor.u32()? as usize, cursor.at));
                    let (number, name, _, rows, at) = head().ok_or_else(broken)?;
                    if rows > (data.len() - at) / 4 {
                        return Err(broken());
                    }
                    let first = all.len();
                    all.extend(referents(&data, at, rows));
                    if by_number.insert(number, classes.len()).is_some() || all.len() >= NONE as usize {
                        return Err(Refusal::Unusual);
                    }
                    let descriptor = database().classes.get(name);
                    classes.push(Class { name: name.to_string(), has_names: false, descriptor, first, rows, stored: BTreeMap::new() });
                    named.push(None);
                }
                Part::Property(number, name, kind, at, whole) => {
                    let class = *by_number.get(&number).ok_or(Refusal::Unusual)?;
                    let Some(kind) = kind.filter(|kind| default_type(*kind).is_some()) else { continue };
                    if let Some(whole) = whole {
                        classes[class].has_names = true;
                        named[class] = Some((whole, at));
                        continue;
                    }
                    let class = &mut classes[class];
                    let Some((name, wanted, migration)) = canonical(class.descriptor, name, kind) else { continue };
                    if !fits(kind, wanted) {
                        return Err(Refusal::Unusual);
                    }
                    let source = Source { block: index, at, kind, wanted, migration };
                    match migration {
                        None => class.add(name, source),
                        Some(to) => to.new_property_names().iter().for_each(|name| class.add(name.to_string(), source)),
                    }
                }
            }
        }

        let mut names = String::new();
        let mut name_starts = Vec::with_capacity(all.len() + 1);
        let mut class_of = Vec::with_capacity(all.len());
        for (index, (class, named)) in classes.iter().zip(named).enumerate() {
            class_of.resize(class.first + class.rows, index as u32);
            let Some((data, at)) = named else {
                // A missing Name column defaults to the class name, shared across all rows.
                name_starts.resize(class.first + class.rows, names.len() as u32);
                continue;
            };
            let mut cursor = Cursor { data: &data, at };
            for _ in 0..class.rows {
                name_starts.push(names.len() as u32);
                names.push_str(&String::from_utf8_lossy(cursor.blob().ok_or_else(broken)?));
            }
            if names.len() >= NONE as usize {
                return Err(Refusal::Unusual);
            }
        }
        name_starts.push(names.len() as u32);

        let referents = Referents::new(&all)?;
        drop(all);
        let count = class_of.len();
        let (parents, order) = family(parenting, &referents, count)?;
        let mut child_starts = vec![0u32; count + 1];
        for parent in parents.iter().filter(|parent| **parent != NONE) {
            child_starts[*parent as usize + 1] += 1;
        }
        // Slot parent + 1 starts at the first child and advances to the end of that parent's slice.
        let mut edges = 0u32;
        for slot in &mut child_starts[1..] {
            let size = *slot;
            *slot = edges;
            edges += size;
        }
        let mut children = vec![0; edges as usize];
        let mut roots = Vec::with_capacity(count - edges as usize);
        for &id in &order {
            match parents[id as usize] {
                NONE => roots.push(id),
                parent => {
                    let next = &mut child_starts[parent as usize + 1];
                    children[*next as usize] = id;
                    *next += 1;
                }
            }
        }
        let kept = Kept {
            columns: blocks.iter().map(|_| None).collect(), dropped: vec![false; blocks.len()], bytes: 0, limit: KEPT_BYTES, clock: 0,
        };
        let place = Self {
            file, blocks, classes, class_of, names, name_starts, parents, child_starts, children, roots, referents,
            shared: OnceCell::new(), kept: RefCell::new(kept), fault: Cell::new(None),
        };
        // a loop of parents hangs from no root, and rbx_binary leaves it out
        let mut reached = order;
        reached.clear();
        reached.extend_from_slice(&place.roots);
        let mut at = 0;
        while at < reached.len() {
            reached.extend_from_slice(place.children(reached[at]));
            at += 1;
        }
        if reached.len() == count { Ok(place) } else { Err(Refusal::Unusual) }
    }

    fn shared(&self, index: u32) -> Option<SharedString> {
        let all = self.shared.get_or_init(|| {
            let mut strings = Vec::new();
            for block in self.blocks.iter().filter(|block| &block.name == b"SSTR") {
                let data = unpack(&self.file, block)?;
                let mut cursor = Cursor { data: &data, at: 0 };
                (cursor.u32()? == 0).then_some(())?;
                for _ in 0..cursor.u32()? {
                    cursor.bytes(16)?; // hash
                    strings.push(SharedString::new(cursor.blob()?.to_vec()));
                }
            }
            Some(strings)
        });
        all.as_ref()?.get(index as usize).cloned()
    }

    fn column(&self, source: &Source, rows: usize) -> Option<Rc<Column>> {
        if let Some(column) = self.kept.borrow_mut().get(source.block) {
            return Some(column);
        }
        let data = unpack(&self.file, &self.blocks[source.block])?;
        let column = Rc::new(Column::new(data, source, rows, &self.referents)?);
        self.kept.borrow_mut().put(source.block, &column);
        Some(column)
    }

    fn sources(&self, id: Id, stored: &str) -> Option<(&Class, usize, &[Source])> {
        let class = &self.classes[*self.class_of.get(id as usize)? as usize];
        Some((class, id as usize - class.first, class.stored.get(stored)?))
    }

    fn faulty<T>(&self, found: Option<T>) -> Option<T> {
        if found.is_none() {
            self.fault.set(Some("cannot decode binary place or model: a property does not hold what its type says"));
        }
        found
    }
}

/// The parent of each instance, and the instances in the order that the file gives them parents.
fn family(blocks: Vec<BlockData>, ids: &Referents, count: usize) -> Outcome<(Vec<u32>, Vec<Id>)> {
    const BROKEN: Refusal = Refusal::Broken("the list of parents is cut short");
    // Valid ids are below count. NONE is a root, so it cannot mark an unseen row.
    let unseen = count as Id;
    let mut parents = vec![unseen; count];
    let mut order = Vec::with_capacity(count);
    for data in blocks {
        let mut cursor = Cursor { data: &data, at: 0 };
        if cursor.u8().ok_or(BROKEN)? != 0 {
            return Err(Refusal::Unusual);
        }
        let rows = cursor.u32().ok_or(BROKEN)? as usize;
        if rows > (data.len() - cursor.at) / 8 {
            return Err(BROKEN);
        }
        let subjects = referents(&data, cursor.at, rows);
        for (subject, parent) in subjects.zip(referents(&data, cursor.at + rows * 4, rows)) {
            let (id, above) = (ids.id(subject), if parent == -1 { NONE } else { ids.id(parent) });
            if id == NONE || (above == NONE && parent != -1) || parents[id as usize] != unseen {
                return Err(Refusal::Unusual);
            }
            parents[id as usize] = above;
            order.push(id);
        }
    }
    if order.len() == count { Ok((parents, order)) } else { Err(Refusal::Unusual) }
}

impl Tree for Place {
    fn len(&self) -> usize {
        self.class_of.len()
    }

    fn roots(&self) -> &[Id] {
        &self.roots
    }

    fn class(&self, id: Id) -> &str {
        &self.classes[self.class_of[id as usize] as usize].name
    }

    fn name(&self, id: Id) -> &str {
        let at = id as usize;
        let name = &self.names[self.name_starts[at] as usize..self.name_starts[at + 1] as usize];
        if name.is_empty() && !self.classes[self.class_of[at] as usize].has_names {
            return self.class(id);
        }
        name
    }

    fn parent(&self, id: Id) -> Option<Id> {
        Some(self.parents[id as usize]).filter(|parent| *parent != NONE)
    }

    fn children(&self, id: Id) -> &[Id] {
        &self.children[self.child_starts[id as usize] as usize..self.child_starts[id as usize + 1] as usize]
    }

    fn stored(&self, id: Id) -> Vec<&str> {
        let class = &self.classes[self.class_of[id as usize] as usize];
        // a migration can refuse a value, and then the name is not there
        class.stored.iter()
            .filter(|(name, sources)| sources[0].migration.is_none() || self.value(id, name).is_some())
            .map(|(name, _)| name.as_str()).collect()
    }

    fn value(&self, id: Id, stored: &str) -> Option<Variant> {
        let (class, row, sources) = self.sources(id, stored)?;
        sources.iter().find_map(|source| {
            let column = self.faulty(self.column(source, class.rows))?;
            let value = self.faulty(column.value(source, row, |index| self.shared(index)))?;
            match source.migration {
                None => Some(value),
                Some(migration) => migration.perform(&value).ok(),
            }
        })
    }

    fn visit_string(&self, id: Id, stored: &str, visit: &mut dyn FnMut(&str)) -> bool {
        let Some((class, row, sources)) = self.sources(id, stored) else { return false };
        let source = &sources[0];
        if source.migration.is_none() && source.kind == kind::STRING && source.wanted == VariantType::String {
            let Some(column) = self.faulty(self.column(source, class.rows)) else { return false };
            let Some(blob) = self.faulty(column.cursor(row, 0).blob()) else { return false };
            visit(&String::from_utf8_lossy(blob));
        } else {
            let Some(Variant::String(text)) = self.value(id, stored) else { return false };
            visit(&text);
        }
        true
    }

    fn reference(&self, id: Id, stored: &str) -> Option<Id> {
        let (class, row, sources) = self.sources(id, stored)?;
        let source = sources.iter().find(|source| matches!(source.kind, kind::REF | kind::CONTENT))?;
        let column = self.faulty(self.column(source, class.rows))?;
        if source.kind == kind::CONTENT && column.tags[row] != 2 {
            return None;
        }
        Some(column.marks[row]).filter(|target| *target != NONE)
    }

    fn shape(&self, id: Id) -> Option<usize> {
        Some(self.class_of[id as usize] as usize)
    }

    fn names(&self, id: Id) -> Vec<&str> {
        self.classes[self.class_of[id as usize] as usize].stored.keys().map(String::as_str).collect()
    }

    fn may_be(&self, id: Id, stored: &str, types: &[VariantType]) -> bool {
        self.sources(id, stored).is_some_and(|(_, _, sources)| may_be(sources, types))
    }

    fn names_of_types(&self, id: Id, types: &[VariantType]) -> Vec<&str> {
        self.classes[self.class_of[id as usize] as usize].stored.iter()
            .filter(|(_, sources)| may_be(sources, types))
            .map(|(name, _)| name.as_str()).collect()
    }

    fn fault(&self) -> Option<&str> {
        self.fault.take()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use rbx_binary::{CompressionType, Serializer};
    use rbx_dom_weak::types::ContentType;
    use rbx_dom_weak::{InstanceBuilder, WeakDom, ustr};

    fn saved(dom: &WeakDom, compression: CompressionType) -> Vec<u8> {
        let mut file = Vec::new();
        Serializer::new().compression_type(compression).serialize(&mut file, dom, dom.root().children()).unwrap();
        file
    }

    fn every_type() -> WeakDom {
        let target = Ref::new();
        let turned = Matrix3::new(Vector3::new(0.6, 0.0, 0.8), Vector3::new(0.0, 1.0, 0.0), Vector3::new(-0.8, 0.0, 0.6));
        let make = |n: i32| {
            let f = n as f32 + 0.25;
            let at = CFrame::new(Vector3::new(f, -f, 1e9), if n % 2 == 0 { turned } else { Matrix3::identity() });
            let custom = CustomPhysicalProperties::new(f, 0.5, 0.25, 1.0, 2.0, if n == 1 { 1.0 } else { 0.5 });
            let point = |time| NumberSequenceKeypoint::new(time, f, 0.125);
            let color = |time| ColorSequenceKeypoint::new(time, Color3::new(f, 0.5, 0.0));
            let values: Vec<(&str, Variant)> = vec![
                ("Blob", BinaryString::from(vec![0, 255, n as u8]).into()),
                ("Bool", (n % 2 == 0).into()),
                ("Int32", (-70_000 * n).into()),
                ("Int64", (i64::MIN + i64::from(n)).into()),
                ("Float32", (-f).into()),
                ("Float64", (f64::from(n) / 3.0).into()),
                ("UDim", UDim::new(f, -n).into()),
                ("UDim2", UDim2::new(UDim::new(f, 1), UDim::new(-f, -300 * n)).into()),
                ("Ray", Ray::new(Vector3::new(f, 1.0, 2.0), Vector3::new(3.0, f, 5.0)).into()),
                ("Faces", if n == 1 { Faces::TOP } else { Faces::all() }.into()),
                ("Axes", if n == 1 { Axes::X } else { Axes::all() }.into()),
                ("Brick", BrickColor::from_number(if n == 1 { 21 } else { 1020 }).unwrap().into()),
                ("Color", Color3::new(f, 0.5, 0.0).into()),
                ("Vector2", Vector2::new(f, -f).into()),
                ("Vector3", Vector3::new(f, -f, 1e-20).into()),
                ("CFrame", at.into()),
                ("Maybe", Variant::OptionalCFrame((n != 1).then_some(at))),
                ("Enum", Enum::from_u32(70_000 + n as u32).into()),
                ("Ref", if n == 1 { target } else { Ref::none() }.into()),
                ("Int16", Vector3int16::new(-300, n as i16, 7).into()),
                ("Numbers", NumberSequence { keypoints: (0..=n).map(|k| point(k as f32)).collect() }.into()),
                ("Colors", ColorSequence { keypoints: (0..=n).map(|k| color(k as f32)).collect() }.into()),
                ("Range", NumberRange::new(f, 9.0).into()),
                ("Rect", Rect::new(Vector2::new(f, 1.0), Vector2::new(2.0, -f)).into()),
                ("Physical", if n == 3 { PhysicalProperties::Default } else { PhysicalProperties::Custom(custom) }.into()),
                ("Shared", SharedString::new(vec![n as u8; 40]).into()),
                ("UniqueId", UniqueId::new(n as u32, 0x0102_0304, i64::from(n) - 5).into()),
                ("Font", Font::regular(&format!("rbxasset://é{n}")).into()),
                ("Allowed", SecurityCapabilities::from_bits(n as u64 | 1 << 40).into()),
                ("Content", match n {
                    1 => Content::none(),
                    2 => Content::from_referent(target),
                    _ => Content::from_uri(format!("rbxassetid://{n}")),
                }.into()),
                ("Attributes", Attributes::new().with("Level", f64::from(n)).with("Rig", BinaryString::from(b"R6".to_vec())).into()),
                ("Tags", Tags::from(vec![format!("Tag{n}"), "é".to_string()]).into()),
            ];
            InstanceBuilder::new("Folder").with_name(format!("Folder {n}")).with_properties(values)
        };
        let known = InstanceBuilder::new("Part").with_name("Known").with_referent(target)
            .with_property("Color", Color3uint8::new(1, 200, 255)).with_property("Transparency", 0.5f32);
        let mesh = InstanceBuilder::new("MeshPart").with_name("Mesh").with_property("MeshId", ContentId::from("rbxassetid://1"));
        let label = InstanceBuilder::new("TextLabel").with_name("\u{1F30E}").with_property("Font", Enum::from_u32(3))
            .with_property("Text", "line\nline");
        let folders = (1..5).map(make).chain([known, mesh, label, InstanceBuilder::new("Folder")]);
        WeakDom::new(InstanceBuilder::new("DataModel").with_children([InstanceBuilder::new("Workspace").with_children(folders)]))
    }

    fn agree(place: &Place, dom: &WeakDom, what: &str) -> usize {
        let mut pairs: Vec<(Id, Ref)> = Vec::new();
        assert_eq!(place.roots().len(), dom.root().children().len(), "{what}");
        pairs.extend(place.roots().iter().copied().zip(dom.root().children().iter().copied()));
        let mut at = 0;
        while at < pairs.len() {
            let (id, referent) = pairs[at];
            let instance = dom.get_by_ref(referent).unwrap();
            assert_eq!((place.class(id), place.name(id)), (instance.class.as_str(), instance.name.as_str()), "{what}");
            assert_eq!(place.children(id).len(), instance.children().len(), "{what}");
            assert!(place.children(id).iter().all(|child| place.parent(*child) == Some(id)), "{what}");
            pairs.extend(place.children(id).iter().copied().zip(instance.children().iter().copied()));
            at += 1;
        }
        assert_eq!(pairs.len(), place.len(), "{what}");
        let refs: HashMap<Ref, Id> = pairs.iter().map(|(id, referent)| (*referent, *id)).collect();
        let mut unique: HashMap<String, usize> = HashMap::new();
        let mut values = 0;
        for (id, referent) in pairs {
            let instance = dom.get_by_ref(referent).unwrap();
            let mut names: Vec<&str> = instance.properties.keys().map(|name| name.as_str()).collect();
            names.sort_unstable();
            assert_eq!(place.stored(id), names, "{what}: {}", instance.class);
            for name in names {
                values += 1;
                let where_ = || format!("{what}: {}.{name}", instance.class);
                let (value, expected) = (place.value(id, name).unwrap(), &instance.properties[&ustr(name)]);
                // rbx_binary gives the objects of a Content column out in reverse, so one of several is only known to be there
                if let Variant::Content(content) = expected && matches!(content.value(), ContentType::Object(_)) {
                    assert!(place.reference(id, name).is_some(), "{}", where_());
                    continue;
                }
                let target = match expected {
                    Variant::Ref(target) => Some(*target),
                    _ => None,
                };
                match (expected, &value) {
                    (Variant::UniqueId(kept), Variant::UniqueId(read)) => {
                        // WeakDom makes a new one for an instance that repeats one
                        let seen = unique.entry(format!("{read:?}")).or_default();
                        *seen += 1;
                        assert!(kept == read || *seen > 1, "{}", where_());
                    }
                    // NaN is not equal to itself
                    _ if target.is_none() => assert!(value == *expected || format!("{value:?}") == format!("{expected:?}"), "{}", where_()),
                    _ => assert_eq!(value.ty(), expected.ty(), "{}", where_()),
                }
                assert_eq!(place.reference(id, name), target.and_then(|target| refs.get(&target).copied()), "{}", where_());
                assert!(place.may_be(id, name, &[value.ty()]), "{}", where_());
            }
            assert!(place.fault().is_none(), "{what}: {}", instance.class);
        }
        values
    }

    #[test]
    fn every_type_reads_as_rbx_binary_reads_it() {
        let dom = every_type();
        for compression in [CompressionType::None, CompressionType::Lz4, CompressionType::Zstd] {
            let file = saved(&dom, compression);
            let values = agree(&Place::open(file.clone()).unwrap(), &rbx_binary::from_reader(file.as_slice()).unwrap(), "every type");
            assert!(values > 150, "{values}");
        }
        let empty = saved(&WeakDom::new(InstanceBuilder::new("DataModel")), CompressionType::Zstd);
        assert_eq!(Place::open(empty).unwrap().len(), 0);
    }

    #[test]
    fn batches_keep_block_order_and_failed_slots() {
        let item = |index: usize| (index % 19 != 0).then_some(index);
        let expected: Vec<_> = (0..301).map(item).collect();
        assert_eq!(each(301, 1 << 20, item), expected);
        assert_eq!(each(301, 1000, item), expected);
    }

    #[test]
    fn valid_source_borrows_the_selected_row() {
        let script = |text: &str| InstanceBuilder::new("ModuleScript").with_property("Source", text);
        let long = "á🪐e\u{301}\r\n".repeat(4096);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([script("first"), script(&long)]));
        for compression in [CompressionType::None, CompressionType::Lz4, CompressionType::Zstd] {
            let place = Place::open(saved(&dom, compression)).unwrap();
            let id = place.roots()[1];
            let (class, row, sources) = place.sources(id, "Source").unwrap();
            let column = place.column(&sources[0], class.rows).unwrap();
            let bytes = column.cursor(row, 0).blob().unwrap();
            let mut visits = 0;
            assert!(place.visit_string(id, "Source", &mut |text| {
                assert_eq!(text, long.as_str());
                assert!(std::ptr::eq(text.as_bytes(), bytes));
                visits += 1;
            }));
            assert_eq!(visits, 1);
            assert!(!place.visit_string(id, "source", &mut |_| panic!("wrong case")));
            assert!(place.fault().is_none());
        }
    }

    #[test]
    fn long_property_headers_and_reference_columns() {
        let target = Ref::new();
        let name = "P".repeat(PREFIX + 1);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            InstanceBuilder::new("Part").with_referent(target),
            InstanceBuilder::new("Folder").with_property(name.as_str(), 17i32).with_property("Ref", target),
        ]));
        for compression in [CompressionType::None, CompressionType::Lz4, CompressionType::Zstd] {
            let place = Place::open(saved(&dom, compression)).unwrap();
            let id = place.roots()[1];
            assert_eq!(place.names_of_types(id, &[VariantType::Int32]), [name.as_str()]);
            assert!(place.kept.borrow().columns.iter().all(Option::is_none));
            assert_eq!(place.value(id, &name), Some(Variant::Int32(17)));
            let (class, _, sources) = place.sources(id, &name).unwrap();
            let block = &place.blocks[sources[0].block];
            if !block.packed {
                let column = place.column(&sources[0], class.rows).unwrap();
                assert!(std::ptr::eq(&*column.data, &place.file[block.at..block.at + block.stored]));
                assert_eq!(column.bytes(), 0);
                let spent = AtomicUsize::new(MAX_TREE - block.size + 1);
                assert!(part(&place.file, block, &spent).is_none());
            }
            assert_eq!(place.reference(id, "Ref"), Some(place.roots()[0]));
            let (_, _, refs) = place.sources(id, "Ref").unwrap();
            let column = place.column(&refs[0], class.rows).unwrap();
            assert_eq!(column.marks.len(), class.rows);
            assert_eq!(column.bytes(), column.marks.capacity() * 4);
        }
    }

    #[test]
    fn missing_names_share_the_class_name_but_explicit_empty_names_survive() {
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            InstanceBuilder::new("Folder").with_name("abc"),
            InstanceBuilder::new("Folder").with_name("def"),
            InstanceBuilder::new("Part").with_name(""),
            InstanceBuilder::new("Part").with_name("last"),
        ]));
        let mut file = saved(&dom, CompressionType::None);
        let pattern = b"Name\x01\x03\0\0\0abc";
        let at = file.windows(pattern.len()).position(|bytes| bytes == pattern).unwrap();
        file[at..at + 4].copy_from_slice(b"Test");
        let place = Place::open(file).unwrap();
        let roots = place.roots();
        assert_eq!(place.name(roots[0]), "Folder");
        assert!(std::ptr::eq(place.name(roots[0]), place.name(roots[1])));
        assert_eq!(place.name(roots[2]), "");
        assert_eq!(place.name(roots[3]), "last");
    }

    #[test]
    fn adjacent_parents_and_leaves_keep_their_own_slices() {
        let folder = |name: &str| InstanceBuilder::new("Folder").with_name(name);
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([
            folder("first").with_children([folder("a"), folder("b").with_children([folder("nested")])]),
            folder("leaf"),
            folder("last").with_children([folder("c"), folder("d")]),
        ]));
        let mut file = saved(&dom, CompressionType::None);
        let place = Place::open(file.clone()).unwrap();
        let names = |ids: &[Id]| ids.iter().map(|id| place.name(*id)).collect::<Vec<_>>();
        let roots = place.roots();
        assert_eq!(names(roots), ["first", "leaf", "last"]);
        assert_eq!(names(place.children(roots[0])), ["a", "b"]);
        assert_eq!(names(place.children(place.children(roots[0])[1])), ["nested"]);
        assert!(place.children(roots[1]).is_empty());
        assert_eq!(names(place.children(roots[2])), ["c", "d"]);

        // Make each child its own parent.
        let at = blocks(&file).unwrap().iter().find(|block| &block.name == b"PRNT").unwrap().at + 5;
        let end = at + place.len() * 4;
        file.copy_within(at..end, end);
        assert!(matches!(Place::open(file), Err(Refusal::Unusual)));
    }

    #[test]
    fn a_root_repeated_in_another_parent_block_is_still_a_duplicate() {
        let ids = Referents::new(&[0, 1]).unwrap();
        // Version zero, one row, subject zero, parent -1.
        let root = || BlockData::Decoded(vec![0, 1, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1]);
        assert!(matches!(family(vec![root(), root()], &ids, 2), Err(Refusal::Unusual)));
    }

    #[test]
    fn shared_strings_require_every_block_and_keep_file_order() {
        let folder = InstanceBuilder::new("Folder").with_property("Shared", SharedString::new(vec![1]));
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children([folder]));
        let file = saved(&dom, CompressionType::None);
        let block = blocks(&file).unwrap().into_iter().find(|block| &block.name == b"SSTR").unwrap();
        let end = block.at + block.stored;
        // The writer can include an empty default and orders its strings by hash.
        let count = u32::from_le_bytes(file[block.at + 4..block.at + 8].try_into().unwrap());
        let mut second = b"SSTR".to_vec();
        for word in [0u32, 29, 0, 0, 1] {
            second.extend(word.to_le_bytes());
        }
        second.extend([0u8; 16]);
        second.extend(1u32.to_le_bytes());
        second.push(2);
        let with = |extra: &[u8]| [&file[..end], extra, &file[end..]].concat();
        let place = Place::open(with(&second)).unwrap();
        assert!((0..count).any(|i| place.shared(i).unwrap().data() == [1]));
        assert_eq!(place.shared(count).unwrap().data(), &[2]);
        second[16] = 1; // Unknown version in the second block.
        let broken = Place::open(with(&second)).unwrap();
        assert!(broken.value(broken.roots()[0], "Shared").is_none());
        assert!(broken.fault().is_some());
    }

    /// Values under names that newer files replaced. The writer brings them to the new name, so the file is patched.
    #[test]
    fn an_old_name_reads_as_rbx_binary_reads_it() {
        let font = |class: &str, number| InstanceBuilder::new(class).with_property("Fonz", Enum::from_u32(number));
        let gui = |inset: bool| InstanceBuilder::new("ScreenGui").with_property("IgnoreGuiInsez", inset);
        let both = font("TextButton", 3).with_property("FontFace", Font::regular("rbxasset://new"));
        let dom = WeakDom::new(InstanceBuilder::new("DataModel")
            .with_children([font("TextLabel", 999), font("TextLabel", 3), both, gui(true), gui(false)]));
        let mut file = saved(&dom, CompressionType::None);
        for old in [b"Fonz\x12".as_slice(), b"IgnoreGuiInsez\x02"] {
            for at in (0..file.len() - old.len()).filter(|at| file[*at..].starts_with(old)).collect::<Vec<_>>() {
                file[at + old.len() - 2] = b't';
            }
        }
        let decoded = rbx_binary::from_reader(file.as_slice()).unwrap();
        let place = Place::open(file).unwrap();
        assert_eq!(place.names_of_types(0, &[]), ["ScreenInsets"]);
        assert_eq!(agree(&place, &decoded, "old names"), 4);
        assert_eq!((place.stored(0), place.stored(1)), (vec!["ScreenInsets"], vec!["ScreenInsets"]));
    }

    #[test]
    fn each_content_keeps_its_own_object() {
        let targets = [Ref::new(), Ref::new(), Ref::new()];
        let parts = targets.map(|target| InstanceBuilder::new("Part").with_referent(target));
        let users = targets.map(|target| InstanceBuilder::new("Folder").with_property("Content", Content::from_referent(target)));
        let dom = WeakDom::new(InstanceBuilder::new("DataModel").with_children(parts.into_iter().chain(users)));
        let place = Place::open(saved(&dom, CompressionType::Lz4)).unwrap();
        let found: Vec<_> = place.roots()[3..].iter().map(|id| place.reference(*id, "Content")).collect();
        assert_eq!(found, place.roots()[..3].iter().copied().map(Some).collect::<Vec<_>>());
    }

    /// Any file that the variable names, as in STUDIOWORKFLOW_PLACES="a.rbxl;b.rbxm".
    #[test]
    #[ignore = "needs files of a real game"]
    fn real_files_read_as_rbx_binary_reads_them() {
        for path in std::env::var("STUDIOWORKFLOW_PLACES").unwrap().split([';', '\n']).filter(|path| !path.is_empty()) {
            let file = std::fs::read(path).unwrap();
            let dom = rbx_binary::from_reader(file.as_slice()).unwrap();
            let place = Place::open(file).unwrap_or_else(|refusal| panic!("{path}: {refusal:?}"));
            println!("{:9} values of {:7} instances agree: {path}", agree(&place, &dom, path), place.len());
        }
    }

    fn read_all(place: &Place) {
        for id in 0..place.len() as Id {
            for name in place.stored(id) {
                place.value(id, name);
                place.reference(id, name);
            }
        }
    }

    #[test]
    fn a_damaged_file_never_panics() {
        for compression in [CompressionType::None, CompressionType::Lz4, CompressionType::Zstd] {
            let file = saved(&every_type(), compression);
            for length in (0..file.len()).step_by(7) {
                assert!(matches!(Place::open(file[..length].to_vec()), Err(Refusal::Broken(_))), "{length}");
            }
            for at in 14..file.len() {
                for change in [0xff, 0x01, 0x80] {
                    let mut damaged = file.clone();
                    damaged[at] ^= change;
                    if let Ok(place) = Place::open(damaged) {
                        read_all(&place);
                    }
                }
            }
        }
    }

    #[test]
    fn a_size_that_cannot_be_true_stops_the_reader() {
        let file = saved(&every_type(), CompressionType::Lz4);
        let block = file.windows(4).position(|name| name == b"INST").unwrap();
        for (at, value) in [(16, u32::MAX), (20, u32::MAX), (block + 4, u32::MAX), (block + 8, u32::MAX), (block + 8, 400 << 20)] {
            let mut damaged = file.clone();
            damaged[at..at + 4].copy_from_slice(&value.to_le_bytes());
            assert!(matches!(Place::open(damaged), Err(Refusal::Broken(_))), "{at} {value}");
        }
    }

    #[test]
    fn blocks_that_are_small_alone_cannot_fill_the_memory_together() {
        let file = saved(&every_type(), CompressionType::Lz4);
        let at = file.windows(4).position(|name| name == b"PRNT").unwrap();
        let mut claim = b"PRNT".to_vec();
        for word in [8, 300 << 20, 0] {
            claim.extend(u32::to_le_bytes(word));
        }
        claim.extend(ZSTD);
        claim.extend([0; 4]);
        let with = |times: usize| [&file[..at], &claim.repeat(times), &file[at..]].concat();
        for (times, reason) in [(1, "does not hold"), (2, "the tree and the names")] {
            assert!(matches!(Place::open(with(times)), Err(Refusal::Broken(why)) if why.contains(reason)), "{times}");
        }
    }

    #[test]
    fn the_start_of_an_lz4_block_is_the_start_of_the_whole() {
        let mut data: Vec<u8> = (0..400u32).flat_map(|n| (n * n).to_le_bytes()).collect();
        data.extend(std::iter::repeat_n(b"abc".as_slice(), 300).flatten());
        for text in [data.clone(), data[1600..].to_vec(), vec![7; 5000]] {
            let packed = lz4_flex::block::compress(&text);
            for want in [0, 1, 4, 15, 16, 200, text.len()] {
                let mut start = vec![0; want];
                lz4_start(&packed, &mut start).unwrap();
                assert_eq!(start, text[..want], "{want}");
            }
        }
        assert!(lz4_start(&[0x10, 65, 9, 0], &mut [0; 40]).is_none());
    }

    #[test]
    fn a_column_that_comes_back_stays() {
        let place = Place::open(saved(&every_type(), CompressionType::Zstd)).unwrap();
        let folder = place.children(place.roots()[0])[0];
        place.kept.borrow_mut().limit = 1;
        let held = || place.kept.borrow().columns.iter().flatten().count();
        place.value(folder, "Blob");
        place.value(folder, "Font");
        assert_eq!(held(), 1, "the limit holds one");
        for _ in 0..3 {
            place.value(folder, "Blob");
            place.value(folder, "Font");
        }
        assert_eq!(held(), 2, "what is asked again and again is kept");
        let clock = place.kept.borrow().dropped.iter().filter(|dropped| **dropped).count();
        assert_eq!(clock, 2);
    }
}
