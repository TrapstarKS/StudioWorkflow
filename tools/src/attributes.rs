//! rbx_binary and rbx_xml already decode AttributesSerialize. Never reparse a fallback blob.
use super::{GetOptions, render};
use rbx_dom_weak::types::Variant;
use serde_json::{Map, Value, json};

const MAX_ITEMS: usize = 64;
const MAX_NAME_BYTES: usize = 256;
const MAX_TEXT_BYTES: usize = 1024 * 1024;
const MAX_POINTS: usize = 64;
const MAX_OUTPUT_BYTES: usize = 32 * 1024;

struct Bytes(usize);

impl std::io::Write for Bytes {
    fn write(&mut self, bytes: &[u8]) -> std::io::Result<usize> {
        self.0 += bytes.len();
        Ok(bytes.len())
    }

    fn flush(&mut self) -> std::io::Result<()> {
        Ok(())
    }
}

pub(super) fn json_bytes(value: &Value) -> usize {
    let mut bytes = Bytes(0);
    serde_json::to_writer(&mut bytes, value).expect("a JSON value is serializable");
    bytes.0
}

pub(super) fn string_bytes(text: &str) -> usize {
    let mut bytes = Bytes(0);
    serde_json::to_writer(&mut bytes, text).expect("a JSON string is serializable");
    bytes.0
}

fn typed(kind: String, value: Value) -> Value {
    Value::Object(Map::from_iter([("type".into(), Value::String(kind)), ("value".into(), value)]))
}

fn has_null(value: &Value) -> bool {
    match value {
        Value::Null => true,
        Value::Array(a) => a.iter().any(has_null),
        Value::Object(o) => o.values().any(has_null),
        _ => false,
    }
}

fn item(value: &Variant, options: GetOptions) -> Result<(Value, Option<Value>), &'static str> {
    let text = match value {
        Variant::BinaryString(bytes) if options.decode_attributes => {
            let bytes: &[u8] = bytes.as_ref();
            if bytes.len() > MAX_TEXT_BYTES {
                return Err("limit_exceeded");
            }
            Some(std::str::from_utf8(bytes).map_err(|_| "invalid_utf8")?)
        }
        Variant::String(s) => Some(s.as_str()),
        _ => None,
    };
    if let Some(text) = text {
        if text.len() > MAX_TEXT_BYTES {
            return Err("limit_exceeded");
        }
        let (slice, page) = options.page(text);
        let result = if options.decode_attributes { typed("String".into(), slice) } else { slice };
        return Ok((result, page));
    }

    match value {
        Variant::ColorSequence(s) if s.keypoints.len() > MAX_POINTS => return Err("limit_exceeded"),
        Variant::NumberSequence(s) if s.keypoints.len() > MAX_POINTS => return Err("limit_exceeded"),
        Variant::EnumItem(e) if e.ty.len() > MAX_NAME_BYTES => return Err("limit_exceeded"),
        Variant::Font(f) if f.family.len() > MAX_NAME_BYTES
            || f.cached_face_id.as_ref().is_some_and(|id| id.len() > MAX_NAME_BYTES) => return Err("limit_exceeded"),
        Variant::Bool(_) | Variant::Int32(_) | Variant::Float32(_) | Variant::Float64(_)
        | Variant::UDim(_) | Variant::UDim2(_) | Variant::BrickColor(_) | Variant::Color3(_)
        | Variant::Vector2(_) | Variant::Vector3(_) | Variant::CFrame(_) | Variant::EnumItem(_)
        | Variant::NumberSequence(_) | Variant::ColorSequence(_) | Variant::NumberRange(_)
        | Variant::Rect(_) | Variant::Font(_) | Variant::BinaryString(_) => {}
        _ => return Err("unsupported_type"),
    }
    if !options.decode_attributes {
        return Ok((render(value, None, &|_| Value::Null), None));
    }
    let kind = format!("{:?}", value.ty());
    let data = match value {
        Variant::Font(f) => json!({"family":f.family,"weight":f.weight.as_u16(),"style":f.style.as_u8()}),
        _ => {
            let mut typed = serde_json::to_value(value).map_err(|_| "unsupported_type")?;
            typed.as_object_mut().and_then(|o| o.remove(&kind)).ok_or("unsupported_type")?
        }
    };
    // serde_json represents non-finite floating point values as null.
    if has_null(&data) {
        return Err("non_finite");
    }
    Ok((typed(kind, data), None))
}

pub(super) fn read(value: &Variant, options: GetOptions, info: &mut Map<String, Value>) -> Value {
    if options.decode_attributes {
        info.insert("attribute_limits".into(), json!({
            "count": MAX_ITEMS, "name_bytes": MAX_NAME_BYTES, "text_bytes": MAX_TEXT_BYTES,
            "keypoints": MAX_POINTS, "output_bytes": MAX_OUTPUT_BYTES,
        }));
    }
    let Variant::Attributes(attrs) = value else {
        if !options.decode_attributes && matches!(value, Variant::BinaryString(_)) {
            return render(value, None, &|_| Value::Null);
        }
        info.insert("attribute_status".into(), json!("invalid_or_unsupported"));
        return Value::Null;
    };
    info.insert("attribute_count".into(), json!(attrs.len()));
    if attrs.len() > MAX_ITEMS || attrs.iter().any(|(key, _)| key.len() > MAX_NAME_BYTES) {
        info.insert("attribute_status".into(), json!("limit_exceeded"));
        return Value::Null;
    }
    let mut output = Map::new();
    let mut pages = Map::new();
    let mut partial = false;
    let mut more = false;
    let mut bytes = 2;
    for (key, value) in attrs.iter() {
        let field = string_bytes(key) + 2;
        let data = match item(value, options) {
            Ok((data, page)) => {
                if let Some(page) = page {
                    more |= page["truncated"] == true;
                    bytes += field + json_bytes(&page);
                    pages.insert(key.clone(), page);
                }
                data
            }
            Err(reason) => {
                partial = true;
                json!({"type": format!("{:?}", value.ty()), "error":reason})
            }
        };
        bytes += field + json_bytes(&data);
        if bytes > MAX_OUTPUT_BYTES {
            info.insert("attribute_status".into(), json!("limit_exceeded"));
            return Value::Null;
        }
        output.insert(key.clone(), data);
    }
    if !pages.is_empty() {
        info.insert("attribute_pages".into(), Value::Object(pages));
        info.insert("attribute_next_offset".into(), json!(more.then_some(options.offset + options.max_chars)));
    }
    if partial || options.decode_attributes {
        info.insert("attribute_status".into(), json!(if partial { "partial" } else { "ok" }));
    }
    Value::Object(output)
}

#[cfg(test)]
mod tests {
    use super::*;
    use rbx_dom_weak::types::Attributes;

    #[test]
    fn escaped_name_and_value_count_in_both_page_and_data_budgets() {
        let key = "A\"\\🧭";
        let options = GetOptions { offset: 0, max_chars: 16_000, paged: true, decode_attributes: true };
        let inspect = |text: &str| {
            let value = Variant::Attributes(Attributes::new().with(key, text.to_string()));
            let mut info = Map::new();
            (read(&value, options, &mut info), info)
        };
        // Padding to the boundary leaves both page counts at four digits.
        let mut text = "\0".repeat(5000);
        let (output, info) = inspect(&text);
        let used = 2 + 2 * (json!(key).to_string().len() + 2)
            + output[key].to_string().len() + info["attribute_pages"][key].to_string().len();
        text.push_str(&"x".repeat(MAX_OUTPUT_BYTES - used));
        let (output, info) = inspect(&text);
        assert_eq!(info["attribute_status"], "ok");
        assert_eq!(output[key]["value"], text);

        text.push('x');
        let (output, info) = inspect(&text);
        assert_eq!(output, Value::Null);
        assert_eq!(info["attribute_status"], "limit_exceeded");
        assert!(!info.contains_key("attribute_pages"));
    }
}
