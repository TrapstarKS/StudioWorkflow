//! Delivery types select a bounded validator before any bytes reach disk or the engine.
use super::{DECODES, MAX_BYTES, numeric_id};
use serde_json::Value;
#[path = "asset_avatar.rs"]
mod avatar;

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
#[repr(u64)]
pub(super) enum Kind {
    Texture = 1,
    TShirt = 2,
    Sound = 3,
    Mesh = 4,
    Accessory = 8,
    Shirt = 11,
    Pants = 12,
    Decal = 13,
    Body = 17,
    Animation = 24,
    Union = 39,
    AnimationPack = 48,
    TexturePack = 63,
    FontFamily = 73,
    FontFace = 74,
}

impl Kind {
    pub(super) fn label(self) -> &'static str {
        match self {
            Self::Mesh => "mesh",
            Self::Texture => "texture",
            Self::Decal => "decal",
            Self::Sound => "sound",
            Self::Animation => "animation",
            Self::AnimationPack => "animation_pack",
            Self::Union => "union",
            Self::TexturePack => "texture_pack",
            Self::FontFamily => "font_family",
            Self::FontFace => "font_face",
            Self::TShirt | Self::Shirt | Self::Pants | Self::Body | Self::Accessory => "clothing",
        }
    }

    pub(super) fn delivered(type_id: u64) -> Option<Self> {
        if (48..=56).contains(&type_id) {
            return Some(Self::AnimationPack);
        }
        [Self::Mesh, Self::Texture, Self::Decal, Self::Sound, Self::Animation, Self::Union,
            Self::TexturePack, Self::FontFamily, Self::FontFace, Self::TShirt, Self::Shirt, Self::Pants]
            .into_iter().find(|&kind| kind as u64 == type_id)
            .or_else(|| match kiu_core::reflect::enum_item_name("AssetType", u32::try_from(type_id).ok()?)? {
                "Face" => Some(Self::Decal),
                "Head" | "DynamicHead" | "Torso" | "LeftArm" | "RightArm" | "LeftLeg" | "RightLeg" => Some(Self::Body),
                name if name == "Hat" || name.ends_with("Accessory") => Some(Self::Accessory),
                _ => None,
            })
    }

    pub(super) fn limit(self) -> usize {
        match self {
            Self::Texture | Self::Mesh | Self::Union | Self::FontFace => super::LARGE_BYTES,
            Self::FontFamily | Self::TexturePack => 256 * 1024,
            Self::TShirt | Self::Shirt | Self::Pants | Self::Decal => 64 * 1024,
            _ => MAX_BYTES,
        }
    }

    pub(super) fn wrapper(self) -> Option<(&'static str, &'static str)> {
        match self {
            Self::Decal => Some(("Decal", "Texture")),
            Self::Shirt => Some(("Shirt", "ShirtTemplate")),
            Self::Pants => Some(("Pants", "PantsTemplate")),
            Self::TShirt => Some(("ShirtGraphic", "Graphic")),
            _ => None,
        }
    }

    pub(super) fn accepts(self, bytes: &[u8]) -> bool {
        if !(16..=self.limit()).contains(&bytes.len()) {
            return false;
        }
        match self {
            Self::Union => kiu_csg::csg_version(bytes).is_some()
                || bytes.starts_with(b"<roblox!\x89\xff\r\n\x1a\n") && bytes.len() >= 32,
            Self::TexturePack => {
                bytes.starts_with(b"<") && !bytes.contains(&0) && !bytes.windows(2).any(|s| s == b"<!")
                    && kiu_texture::parse_texture_pack(bytes).is_some_and(|pack| {
                        let ids = [pack.color, pack.normal, pack.roughness, pack.metalness, pack.height];
                        ids.iter().any(|&id| id != 0) && ids.iter().all(|&id| id <= i64::MAX as u64)
                    })
            }
            Self::FontFamily => serde_json::from_slice::<Value>(bytes).is_ok_and(|family| {
                family["faces"].as_array().is_some_and(|faces| {
                    (1..=256).contains(&faces.len()) && faces.iter().all(|face| {
                        face["assetId"].as_str().is_some_and(|uri| numeric_id(uri).is_some()
                            || uri.starts_with("rbxasset://fonts/") && !uri.contains("..") && !uri.contains('?'))
                    })
                })
            }),
            Self::FontFace => font(bytes),
            Self::Body | Self::Accessory => avatar::wearable(self, bytes),
            Self::AnimationPack => avatar::animation_pack(bytes),
            Self::Decal | Self::Shirt | Self::Pants | Self::TShirt => image_id(self, bytes).is_some(),
            Self::Mesh => bytes.starts_with(b"version ") && bytes[8].is_ascii_digit(),
            Self::Texture => image::ImageReader::new(std::io::Cursor::new(bytes))
                .with_guessed_format().ok().and_then(|r| r.into_dimensions().ok())
                .is_some_and(|(w,h)| (1..=4096).contains(&w) && (1..=4096).contains(&h)),
            Self::Animation => bytes.starts_with(b"<roblox!\x89\xff\r\n\x1a\n"),
            Self::Sound => bytes.starts_with(b"OggS") || bytes.starts_with(b"ID3")
                || bytes.starts_with(b"RIFF") && &bytes[8..12] == b"WAVE"
                || bytes[0] == 0xff && bytes[1] & 0xe0 == 0xe0,
        }
    }

    #[cfg(test)]
    pub(super) fn valid_download(self, bytes: &[u8]) -> bool {
        self.validate_before(bytes, None)
    }

    pub(super) fn validate_before(self, bytes: &[u8], deadline: Option<std::time::Instant>) -> bool {
        if self != Self::Texture {
            return self.accepts(bytes);
        }
        if !(16..=self.limit()).contains(&bytes.len()) {
            return false;
        }
        let Ok(mut reader) = image::ImageReader::new(std::io::Cursor::new(bytes)).with_guessed_format() else {
            return false;
        };
        let mut limits = image::Limits::default();
        limits.max_image_width = Some(4096);
        limits.max_image_height = Some(4096);
        limits.max_alloc = Some(80 * 1024 * 1024);
        reader.limits(limits);
        let Some(_turn) = DECODES.acquire(false, deadline) else { return false };
        reader.decode().is_ok_and(|image| image.width() > 0 && image.height() > 0)
    }
}

// Check the sfnt table directory before handing the file to the font decoder.
fn font(bytes: &[u8]) -> bool {
    fn word(b: &[u8]) -> usize {
        u32::from_be_bytes([b[0], b[1], b[2], b[3]]) as usize
    }
    let face = |offset: usize| {
        let Some(data) = bytes.get(offset..).filter(|d| d.len() >= 12) else { return false };
        if !matches!(&data[..4], [0, 1, 0, 0] | b"OTTO" | b"true") {
            return false;
        }
        let count = usize::from(u16::from_be_bytes([data[4], data[5]]));
        (1..=256).contains(&count) && data.get(12..12 + 16 * count).is_some_and(|tables| {
            tables.chunks_exact(16).all(|t| {
                let offset = word(&t[8..]);
                let size = word(&t[12..]);
                offset <= bytes.len() && size <= bytes.len() - offset
            })
        })
    };
    if bytes.starts_with(b"ttcf") {
        let count = word(&bytes[8..]);
        (1..=256).contains(&count) && bytes.get(12..12 + count * 4)
            .is_some_and(|offsets| offsets.chunks_exact(4).all(|entry| face(word(entry))))
    } else {
        face(0)
    }
}

pub(super) fn image_id(kind: Kind, bytes: &[u8]) -> Option<u64> {
    use xml::reader::{EventReader, XmlEvent};
    let (class, property) = kind.wrapper()?;
    if bytes.len() > 64 * 1024 {
        return None;
    }
    if bytes.starts_with(b"<roblox!") {
        return avatar::image(bytes, class, property);
    }
    if bytes.contains(&0) || bytes.windows(2).any(|s| s == b"<!") {
        return None;
    }
    let mut path = Vec::<String>::new();
    let mut item = false;
    let mut texture = false;
    let mut result = None;
    for event in EventReader::new(bytes) {
        match event.ok()? {
            XmlEvent::StartElement { name, attributes, .. } => {
                if path.len() >= 8 || name.namespace.is_some() {
                    return None;
                }
                let attr = |key: &str| attributes.iter()
                    .find(|a| a.name.local_name == key && a.name.namespace.is_none()).map(|a| a.value.as_str());
                if name.local_name == "Item" {
                    if item || path != ["roblox"] || attr("class") != Some(class) {
                        return None;
                    }
                    item = true;
                }
                if name.local_name == "Content" && attr("name") == Some(property) {
                    if !item || texture || result.is_some() || path != ["roblox", "Item", "Properties"] {
                        return None;
                    }
                    texture = true;
                } else if texture && (path.len() != 4 || name.local_name != "url" || result.is_some()) {
                    return None;
                }
                path.push(name.local_name);
            }
            XmlEvent::Characters(value) if texture => {
                if result.is_some() || path.len() != 5 {
                    return None;
                }
                result = Some(numeric_id(value.trim())?);
            }
            XmlEvent::EndElement { .. } => {
                if texture && path.len() == 4 {
                    result?;
                    texture = false;
                }
                path.pop()?;
            }
            XmlEvent::ProcessingInstruction { .. } => return None,
            _ => {}
        }
    }
    result
}
