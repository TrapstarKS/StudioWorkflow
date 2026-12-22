//! Validate a wearable as data before handing its original bytes to the avatar loader.
use super::{Kind, numeric_id};
use kiu_core::{Variant, WeakDom};
use xml::reader::{EventReader, ParserConfig, XmlEvent};

const MAX_ITEMS: usize = 2048;

fn word(bytes: &[u8], start: usize) -> Option<usize> {
    Some(u32::from_le_bytes(bytes.get(start..start.checked_add(4)?)?.try_into().ok()?) as usize)
}

// The decoder reserves space from the inner counts before reading the arrays.
fn check_counts(tag: &[u8], body: &[u8], remaining: &mut usize, items: usize) -> Option<()> {
    match tag {
        b"INST" => {
            let name = word(body, 4)?;
            if !(1..=512).contains(&name) {
                return None;
            }
            let count = word(body, 9 + name)?;
            *remaining = remaining.checked_sub(count)?;
            body.get(..13 + name + count * 4)?;
        }
        b"PRNT" => {
            let count = word(body, 1)?;
            if count > items {
                return None;
            }
            body.get(..5 + count * 8)?;
        }
        b"META" => {
            let pairs = word(body, 0)?;
            if pairs > MAX_ITEMS || pairs > (body.len() - 4) / 8 {
                return None;
            }
        }
        _ => {}
    }
    Some(())
}

fn binary(bytes: &[u8]) -> Option<()> {
    let items = word(bytes, 20)?;
    let mut remaining = items;
    let mut classes = word(bytes, 16)?;
    if !bytes.starts_with(b"<roblox!\x89\xff\r\n\x1a\n\0\0")
        || !(1..=256).contains(&classes) || !(1..=MAX_ITEMS).contains(&items)
    {
        return None;
    }
    let mut offset = 32;
    let mut budget = 16 * 1024 * 1024usize;
    for _ in 0..4096 {
        let header = bytes.get(offset..offset + 16)?;
        let tag = &header[..4];
        let stored = word(header, 4)?;
        let expanded = word(header, 8)?;
        budget = budget.checked_sub(expanded)?;
        let length = if stored == 0 { expanded } else { stored };
        if length > bytes.len() - offset - 16 || (stored != 0 && stored < 4) {
            return None;
        }
        if tag == b"INST" {
            classes = classes.checked_sub(1)?;
            if expanded > 13 + 512 + items * 5 {
                return None;
            }
        }
        if tag == b"PRNT" && expanded > 5 + items * 8 {
            return None;
        }
        if stored == 0 {
            check_counts(tag, &bytes[offset + 16..offset + 16 + length], &mut remaining, items)?;
        }
        offset += 16 + length;
        if tag == b"END\0" {
            return (offset == bytes.len() && classes == 0).then_some(());
        }
    }
    None
}

pub(super) fn reader(bytes: &[u8]) -> Option<EventReader<&[u8]>> {
    // CDATA is property text. Reject declarations before parsing any entities.
    if bytes.contains(&0) || bytes.split(|&b| b == b'<').skip(1)
        .any(|tag| tag.starts_with(b"!") && !tag.starts_with(b"![CDATA["))
    {
        return None;
    }
    Some(ParserConfig::new().allow_multiple_root_elements(false).create_reader(bytes))
}

fn xml(bytes: &[u8]) -> Option<()> {
    if !bytes.starts_with(b"<roblox") {
        return None;
    }
    let (mut depth, mut items) = (0usize, 0usize);
    for event in reader(bytes)? {
        match event.ok()? {
            XmlEvent::StartElement { name, .. } => {
                depth += 1;
                items += usize::from(name.local_name == "Item");
                if depth > 48 || items > MAX_ITEMS || name.namespace.is_some() {
                    return None;
                }
            }
            XmlEvent::EndElement { .. } => depth = depth.checked_sub(1)?,
            XmlEvent::ProcessingInstruction { .. } => return None,
            _ => {}
        }
    }
    (depth == 0 && items != 0).then_some(())
}

fn model(bytes: &[u8]) -> Option<WeakDom> {
    if bytes.starts_with(b"<roblox!") {
        binary(bytes)?;
    } else {
        xml(bytes)?;
    }
    std::panic::catch_unwind(|| kiu_core::io::load_model_bytes(bytes)).ok()?.ok()
}

pub(super) fn wearable(kind: Kind, bytes: &[u8]) -> bool {
    let Some(dom) = model(bytes) else { return false };
    let (mut accessory, mut geometry) = (false, false);
    for item in dom.descendants() {
        if item.referent() == dom.root_ref() {
            continue;
        }
        match item.class.as_str() {
            "Accessory" | "Hat" => accessory = true,
            "Part" | "MeshPart" | "CharacterMesh" | "SpecialMesh" => geometry = true,
            "Sparkles" | "Fire" | "Smoke" | "ParticleEmitter" | "PointLight" | "SpotLight"
            | "SurfaceLight" | "Beam" | "Trail" if kind == Kind::Accessory => {}
            "Model" | "Folder" | "Attachment" | "Bone" | "FaceControls" | "WrapTarget" | "WrapLayer"
            | "SurfaceAppearance" | "Decal" | "Texture" | "Weld" | "Motor6D" | "WeldConstraint"
            | "Configuration" | "ObjectValue" | "TouchTransmitter" | "Color3Value"
            | "HumanoidRigDescription" | "DigitsRigDescription"
            | "StringValue" | "Vector3Value" | "CFrameValue" | "NumberValue" | "IntValue" | "BoolValue" => {}
            _ => return false,
        }
    }
    geometry && accessory == (kind == Kind::Accessory)
}

pub(super) fn animation_pack(bytes: &[u8]) -> bool {
    let Some(dom) = model(bytes) else { return false };
    let mut animation = false;
    for item in dom.descendants() {
        if item.referent() == dom.root_ref() {
            continue;
        }
        match item.class.as_str() {
            "Animation" => animation = true,
            "Folder" | "StringValue" | "NumberValue" => {}
            _ => return false,
        }
    }
    animation
}

pub(super) fn image(bytes: &[u8], class: &str, property: &str) -> Option<u64> {
    let dom = model(bytes)?;
    let [child] = dom.root().children() else { return None };
    let item = dom.get_by_ref(*child)?;
    if item.class.as_str() != class || !item.children().is_empty() {
        return None;
    }
    let current = match class {
        "Shirt" => "ShirtTemplateContent",
        "Pants" => "PantsTemplateContent",
        "ShirtGraphic" => "GraphicContent",
        "Decal" => "TextureContent",
        _ => return None,
    };
    match item.properties.get(&kiu_core::ustr(current))
        .or_else(|| item.properties.get(&kiu_core::ustr(property)))? {
        Variant::ContentId(id) => numeric_id(id.as_str()),
        Variant::Content(content) => content.as_uri().and_then(numeric_id),
        Variant::String(text) => numeric_id(text),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::InstanceBuilder;

    fn encode(item: InstanceBuilder) -> Vec<u8> {
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let child = dom.insert(dom.root_ref(), item);
        kiu_core::io::encode_binary(&dom, &[child]).unwrap()
    }

    #[test]
    fn uncompressed_chunks_cannot_reserve_more_than_the_header_or_body() {
        let mut body = vec![0u8; 21];
        body[4..8].copy_from_slice(&4u32.to_le_bytes());
        body[8..12].copy_from_slice(b"Part");
        body[13..17].copy_from_slice(&1u32.to_le_bytes());
        let mut remaining = 1;
        assert!(check_counts(b"INST", &body, &mut remaining, 1).is_some());
        assert!(check_counts(b"INST", &body, &mut remaining, 1).is_none());
        remaining = 2;
        assert!(check_counts(b"INST", &body[..20], &mut remaining, 2).is_none());
        body[13..17].copy_from_slice(&u32::MAX.to_le_bytes());
        assert!(check_counts(b"INST", &body, &mut remaining, 2).is_none());
        assert!(check_counts(b"PRNT", &[0xff; 13], &mut remaining, 2).is_none());
        assert!(check_counts(b"META", &[0xff; 12], &mut remaining, 2).is_none());
    }

    #[test]
    fn delivery_type_and_model_must_agree_before_loading_a_wearable() {
        let item = InstanceBuilder::new;
        let hat = encode(item("Accessory").with_child(item("MeshPart")));
        let head = br#"<roblox version="4"><Item class="SpecialMesh" referent="RBX0"><Properties/></Item></roblox>"#;
        for ty in [8, 41] {
            let kind = Kind::delivered(ty).unwrap();
            assert!(kind.accepts(&hat));
            assert!(!kind.accepts(head));
        }
        for ty in [17, 27, 28, 29, 30, 31, 79] {
            let kind = Kind::delivered(ty).unwrap();
            assert!(kind.accepts(head));
            assert!(!kind.accepts(&hat));
        }
        assert_eq!(Kind::delivered(18), Some(Kind::Decal));
        assert!(Kind::delivered(10).is_none());
        let script = encode(item("Accessory").with_child(item("Part")).with_child(item("Script")));
        assert!(!Kind::Accessory.accepts(&script));
        assert!(!Kind::Accessory.accepts(&hat[..hat.len() - 1]));
        let mut oversized = hat;
        oversized[40..44].copy_from_slice(&u32::MAX.to_le_bytes());
        assert!(!Kind::Accessory.accepts(&oversized));
    }

    #[test]
    fn accessory_metadata_is_allowed_but_nested_code_is_rejected() {
        let item = InstanceBuilder::new;
        let accessory = |child| encode(item("Accessory")
            .with_child(item("Part").with_child(item("TouchTransmitter")))
            .with_child(item("Configuration").with_name("ThumbnailConfiguration")
                .with_child(item("Color3Value")).with_child(item("ObjectValue")).with_child(child)));
        assert!(Kind::Accessory.accepts(&accessory(item("NumberValue"))));
        for class in ["Script", "LocalScript", "ModuleScript"] {
            assert!(!Kind::Accessory.accepts(&accessory(item(class))));
        }
        let rig = encode(item("MeshPart").with_child(item("HumanoidRigDescription")
            .with_child(item("DigitsRigDescription"))));
        assert!(Kind::Body.accepts(&rig));
    }

    #[test]
    fn cdata_is_text_in_accessories_and_image_urls() {
        let accessory = br#"<roblox version="4"><Item class="Accessory" referent="RBX0">
            <Properties><string name="Name"><![CDATA[Hat & co]]></string></Properties>
            <Item class="Part" referent="RBX1"><Properties/></Item></Item></roblox>"#;
        assert!(Kind::Accessory.accepts(accessory));
        let decal = br#"<roblox version="4"><Item class="Decal"><Properties>
            <Content name="Texture"><url><![CDATA[rbxassetid://42]]></url></Content>
            </Properties></Item></roblox>"#;
        assert_eq!(super::super::image_id(Kind::Decal, decal), Some(42));
        for declaration in ["<!DOCTYPE roblox>", "<!ENTITY x 'value'>", "<![IGNORE["] {
            assert!(reader(declaration.as_bytes()).is_none());
        }
        assert!(xml(b"<roblox><![CDATA[unfinished</roblox>").is_none());
        assert!(xml(b"<roblox><Item/></roblox><roblox/>").is_none());
    }

    #[test]
    fn classic_hat_effects_are_limited_to_accessories() {
        let item = InstanceBuilder::new;
        for effect in ["Sparkles", "Fire", "Smoke", "ParticleEmitter", "PointLight",
                       "SpotLight", "SurfaceLight", "Beam", "Trail"] {
            let handle = || item("Part").with_child(item(effect));
            assert!(Kind::Accessory.accepts(&encode(item("Hat").with_child(handle()))));
            assert!(!Kind::Body.accepts(&encode(handle())));
        }
        let unsafe_hat = item("Hat").with_child(item("Part")
            .with_child(item("Sparkles").with_child(item("Script"))));
        assert!(!Kind::Accessory.accepts(&encode(unsafe_hat)));
    }

    #[test]
    fn avatar_animation_packs_require_animation_data_and_exclude_code() {
        let item = InstanceBuilder::new;
        let pack = |class| encode(item("Folder").with_child(item("StringValue")
            .with_child(item("Animation").with_child(item(class)))));
        let valid = pack("NumberValue");
        assert_eq!(Kind::AnimationPack.label(), "animation");
        for ty in 48..=56 {
            assert_eq!(Kind::delivered(ty), Some(Kind::AnimationPack));
            assert!(Kind::delivered(ty).unwrap().accepts(&valid));
        }
        assert_eq!(Kind::delivered(24), Some(Kind::Animation));
        assert!(!Kind::AnimationPack.accepts(&encode(item("Folder").with_child(item("StringValue")))));
        for class in ["Script", "ModuleScript", "LocalScript", "Part", "BoolValue"] {
            assert!(!Kind::AnimationPack.accepts(&pack(class)));
        }
    }

    #[test]
    fn binary_clothing_only_names_the_expected_image() {
        let shirt = encode(InstanceBuilder::new("Shirt")
            .with_property("ShirtTemplate", Variant::ContentId("rbxassetid://42".into())));
        assert_eq!(super::super::image_id(Kind::Shirt, &shirt), Some(42));
        assert!(!Kind::Pants.accepts(&shirt));
        for kind in [Kind::Pants, Kind::Decal, Kind::TShirt] {
            let (class, property) = kind.wrapper().unwrap();
            let bytes = encode(InstanceBuilder::new(class)
                .with_property(property, Variant::ContentId("rbxassetid://43".into())));
            assert_eq!(super::super::image_id(kind, &bytes), Some(43));
            assert!(!Kind::Shirt.accepts(&bytes));
        }
    }
}
