//! The newest saved versions of the place, or what one of them holds, read with the Studio account that joins
//! Team Create. Reads only: the list of versions and at most one download, and nothing is kept on disk.

use crate::paths;
use kiu_core::{Doc, Variant};
use kiu_net::account::Session;
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};
use std::time::Duration;

const MOST_BYTES: u64 = 512 * 1024 * 1024;
/// Pages of ten. Team Create saves an active place every few minutes, so ten versions are gone in less than an hour.
const MOST_PAGES: usize = 30;
type Answer<T> = Result<T, String>;

/// Newest first: (number, creation time as Roblox writes it).
fn versions(listing: &Value) -> Vec<(u64, String)> {
    let mut found: Vec<(u64, String)> = listing["data"].as_array().into_iter().flatten()
        .filter_map(|v| Some((v["assetVersionNumber"].as_u64().filter(|n| *n > 0)?, v["created"].as_str()?.to_owned())))
        .collect();
    found.sort_by(|a, b| b.0.cmp(&a.0));
    found
}

fn page(place: u64, cursor: &str) -> String {
    let mut url = format!("https://develop.roblox.com/v1/assets/{place}/saved-versions?limit=10&sortOrder=Desc");
    if !cursor.is_empty() {
        url.push_str("&cursor=");
        for byte in cursor.bytes() {
            if byte.is_ascii_alphanumeric() { url.push(byte as char) } else { url.push_str(&format!("%{byte:02X}")) }
        }
    }
    url
}

/// The versions, newest first, until one for which `far` is true or the last page allowed.
fn listed(mut get: impl FnMut(&str) -> Answer<Value>, place: u64, far: impl Fn(&(u64, String)) -> bool) -> Answer<Vec<(u64, String)>> {
    let (mut all, mut cursor) = (Vec::new(), String::new());
    for _ in 0..MOST_PAGES {
        let listing = get(&page(place, &cursor))?;
        let found = versions(&listing);
        let done = found.last().is_none_or(&far);
        all.extend(found);
        cursor = listing["nextPageCursor"].as_str().unwrap_or_default().to_owned();
        if done || cursor.is_empty() {
            break;
        }
    }
    if all.is_empty() { Err("saved_versions_refused".into()) } else { Ok(all) }
}

fn location(answer: &Value) -> Option<&str> {
    let url = answer["locations"][0]["location"].as_str()?;
    let host = url.strip_prefix("https://")?.split(['/', '?']).next()?;
    (host.ends_with(".rbxcdn.com") || host.ends_with(".roblox.com")).then_some(url)
}

/// Each watched script by its path in `Files/`, named by the code that names it for the bridge.
fn scripts(doc: &Doc) -> Answer<Map<String, Value>> {
    let mut layout = paths::Layout::default();
    layout.refresh(doc);
    let mut found = Map::new();
    for placed in &layout.scripts {
        let source = match doc.get_prop(placed.r, "Source") {
            Some(Variant::String(text)) => text,
            _ => return Err("saved_source_unreadable".into()),
        };
        let digest: String = Sha256::digest(source.as_bytes()).iter().map(|b| format!("{b:02x}")).collect();
        found.insert(placed.file(doc).0, json!(digest));
    }
    Ok(found)
}

fn bytes_of(url: &str) -> Answer<Vec<u8>> {
    let agent: ureq::Agent = ureq::Agent::config_builder().timeout_global(Some(Duration::from_secs(150))).build().into();
    let mut answer = agent.get(url).call().map_err(|_| "saved_download_failed")?;
    answer.body_mut().with_config().limit(MOST_BYTES).read_to_vec().map_err(|_| "saved_download_failed".into())
}

/// The clock that stamps the versions, against the one of this computer: when each question left, the second that
/// the answer names and when it arrived. Asked until that second turns, which tells the fraction it leaves out.
/// Asked without the account.
fn clock() -> Answer<Vec<Value>> {
    let agent: ureq::Agent = ureq::Agent::config_builder().http_status_as_error(false)
        .timeout_global(Some(Duration::from_secs(20))).build().into();
    let mut asked: Vec<Value> = Vec::new();
    for _ in 0..8 {
        let before = crate::now();
        let answer = agent.get("https://apis.roblox.com/").call().map_err(|_| "roblox_clock_unavailable")?;
        let after = crate::now();
        let second = answer.headers().get("date").and_then(|v| v.to_str().ok()).ok_or("roblox_clock_unavailable")?;
        let turned = asked.last().is_some_and(|last| last[1] != second);
        asked.push(json!([before, second, after]));
        if turned {
            break;
        }
        std::thread::sleep(Duration::from_millis(150));
    }
    Ok(asked)
}

/// How many instances each service holds.
fn instances(doc: &Doc) -> Map<String, Value> {
    let mut found = Map::new();
    for &service in doc.children_of(doc.root()) {
        let mut stack = vec![service];
        let mut count = 0;
        while let Some(r) = stack.pop() {
            let children = doc.children_of(r);
            count += children.len();
            stack.extend(children);
        }
        found.insert(doc.name_of(service).to_string(), json!(count));
    }
    found
}

/// Without a version, only the list and the clock: the time alone can tell that nothing was saved. The list goes
/// back to the first version from before `back_to`, a time as Roblox writes it.
fn read(place: u64, wanted: Option<u64>, back_to: Option<&str>) -> Answer<Value> {
    let session = Session::from_studio().map_err(|_| "studio_account_unavailable")?;
    let versions = listed(|url| session.get_json(url).map_err(|_| "saved_versions_refused".into()), place, |(number, created)| {
        wanted.map_or_else(|| back_to.is_none_or(|time| created.as_str() < time), |wanted| *number <= wanted)
    })?;
    let Some(wanted) = wanted else {
        return Ok(json!({
            "place_id": place, "clock": clock()?,
            "versions": versions.iter().map(|(n, at)| json!({ "version": n, "created": at })).collect::<Vec<_>>(),
        }));
    };
    let (version, created) = versions.into_iter().find(|v| v.0 == wanted).ok_or("saved_version_not_listed")?;
    let answer = session.get_json(&format!("https://assetdelivery.roblox.com/v2/assetId/{place}/version/{version}"))
        .map_err(|_| "saved_version_refused")?;
    let data = bytes_of(location(&answer).ok_or("saved_version_refused")?)?;
    let doc = Doc::new(kiu_core::io::read_dom(&data).map_err(|_| "saved_place_unreadable")?);
    Ok(json!({
        "place_id": place, "version": version, "created": created,
        "instances": instances(&doc), "scripts": scripts(&doc)?,
    }))
}

pub fn report(place: u64, version: Option<u64>, back_to: Option<&str>) -> i32 {
    let (body, code) = match read(place, version, back_to) {
        Ok(body) => (body, 0),
        Err(error) => (json!({ "place_id": place, "error": error }), 1),
    };
    println!("{body}");
    code
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versions_come_newest_first_and_only_with_a_number_and_a_time() {
        let listing = json!({"data": [
            {"assetVersionNumber": 134, "created": "2026-12-25T00:52:00.1Z"},
            {"assetVersionNumber": 135, "created": "2026-12-25T02:12:58Z", "isPublished": false},
            {"assetVersionNumber": 0, "created": "2026-12-25T02:12:58Z"}, {"assetVersionNumber": 136}, {"created": "x"},
        ]});
        assert_eq!(versions(&listing).iter().map(|v| v.0).collect::<Vec<_>>(), [135, 134]);
        assert!(versions(&json!({"errors": [{"code": 0}]})).is_empty());
    }

    #[test]
    fn the_list_goes_back_as_far_as_it_is_asked() {
        // Version 100 is of 10:00, and each one before it a minute older.
        let pages = |asked: &std::cell::RefCell<Vec<String>>, url: &str| {
            asked.borrow_mut().push(url.to_owned());
            let from = url.split_once("&cursor=").map_or(100, |(_, c)| c.trim_end_matches("%3D").parse::<u64>().unwrap());
            let data: Vec<Value> = (from - 9..=from).rev()
                .map(|n| json!({"assetVersionNumber": n, "created": format!("2026-12-25T09:{:02}:00.5Z", n - 41)})).collect();
            Ok(json!({"data": data, "nextPageCursor": if from > 60 { json!(format!("{}=", from - 10)) } else { Value::Null }}))
        };
        for (far, count, last) in [("2026-12-25T09:55", 1, 91), ("2026-12-25T09:45", 2, 81), ("2020", 5, 51)] {
            let asked = Default::default();
            let found = listed(|url| pages(&asked, url), 7, |v| v.1.as_str() < far).unwrap();
            assert_eq!((asked.borrow().len(), found.last().unwrap().0, found[0].0), (count, last, 100), "{far}");
        }
        assert!(page(7, "a=/").ends_with("sortOrder=Desc&cursor=a%3D%2F"));
        assert!(listed(|_| Ok(json!({"errors": []})), 7, |_| false).is_err());
    }

    #[test]
    fn a_copy_comes_only_from_roblox() {
        let at = |url: &str| json!({"locations": [{"location": url}]});
        assert!(location(&at("https://c0.rbxcdn.com/abc?x=1")).is_some());
        for bad in ["http://c0.rbxcdn.com/abc", "https://rbxcdn.com.example.com/a", "https://example.com/.rbxcdn.com", ""] {
            assert!(location(&at(bad)).is_none(), "{bad}");
        }
        assert!(location(&json!({"errors": [{"message": "refused"}]})).is_none());
    }

    #[test]
    fn scripts_are_named_as_the_bridge_names_them() {
        use kiu_core::{InstanceBuilder, WeakDom};
        let mut dom = WeakDom::new(InstanceBuilder::new("DataModel"));
        let root = dom.root_ref();
        let service = dom.insert(root, InstanceBuilder::new("ReplicatedStorage").with_name("ReplicatedStorage"));
        dom.insert(service, InstanceBuilder::new("ModuleScript").with_name("Main")
            .with_property("Source", Variant::String("return 1".into())));
        let doc = Doc::new(dom);
        let found = scripts(&doc).unwrap();
        assert_eq!(found.len(), 1);
        assert_eq!(Value::Object(instances(&doc)), json!({"ReplicatedStorage": 1}));
        assert_eq!(found["ReplicatedStorage/Main.luau"], "486d9affb60dbb0063b03d8e23a6ccf6364ce203dc3a9f56f20e750eb41ecade");
    }
}
