//! The player identity belongs to the game. Only its appearance comes from the verified session.
use kiu_core::{Doc, Ref, Variant};
use kiu_engine::{AvatarLoad, PlayIdentity, assets::AssetRun, files::Files};
use kiu_render::{ViewportCull, scene};
use serde_json::{Value, json};
use std::time::Duration;

pub(crate) struct Session<'a> {
    pub account: u64,
    pub run: &'a std::sync::Arc<AssetRun>,
}

impl Session<'_> {
    pub(crate) fn appearance(&self, name: &str, user_id: i64) -> Option<PlayIdentity> {
        self.identity(name, user_id, AvatarLoad::start)
    }

    fn identity(
        &self, name: &str, user_id: i64,
        start: impl FnOnce(i64, &str, Files) -> AvatarLoad,
    ) -> Option<PlayIdentity> {
        let account = i64::try_from(self.account).ok().filter(|&id| id > 0)?;
        let avatar = start(account, name, Files::of_run(self.run));
        Some(PlayIdentity { user_id, name: name.to_owned(), display_name: name.to_owned(), avatar: Some(avatar) })
    }
}

fn character(doc: &Doc) -> Option<Ref> {
    let players = doc.service("Players")?;
    let player = doc.find_child_of_class(players, "Player")?;
    let Variant::Ref(actor) = doc.get_prop(player, "Character")? else { return None };
    doc.in_world(actor).then_some(actor)
}

fn in_view(doc: &Doc, actor: Ref, root: Ref, view: ViewportCull) -> bool {
    let Some((p, _)) = scene::cframe_of(&doc.dom, root, "CFrame") else { return false };
    let mut radius = 0_f32;
    for part in doc.walk_descendants(actor).filter(|&r| doc.is_a(r, "BasePart")) {
        let Some(Variant::Vector3(size)) = doc.get_prop(part, "Size") else { continue };
        let Some((at, _)) = scene::cframe_of(&doc.dom, part, "CFrame") else { continue };
        let extent = glam::Vec3::new(size.x, size.y, size.z).length() * 0.5;
        radius = radius.max(at.distance(p) + extent);
    }
    view.visible([p.x, p.y, p.z, radius])
}

pub(super) fn visible(doc: &Doc, view: ViewportCull, dresses: impl FnOnce(Ref) -> bool) -> bool {
    if doc.service("StarterPlayer").is_some_and(|sp| {
        doc.find_child(sp, "StarterCharacter").is_some()
            || matches!(doc.get_prop(sp, "LoadCharacterAppearance"), Some(Variant::Bool(false)))
    }) {
        return false;
    }
    let Some(actor) = character(doc) else { return false };
    dresses(actor) && doc.find_child(actor, "HumanoidRootPart").is_some_and(|root| in_view(doc, actor, root, view))
}

pub(super) struct Camera {
    pub load: AvatarLoad,
    applied: bool,
}

#[derive(Default)]
pub(super) struct Frame {
    pub pending: bool,
    pub waited: Duration,
    missing: Vec<String>,
}

impl Camera {
    pub(super) fn new(load: AvatarLoad) -> Self {
        Self { load, applied: false }
    }

    pub(super) fn frame(
        &mut self, waited: Duration, step: impl FnOnce() -> Result<u32, String>,
    ) -> Result<Frame, String> {
        // If the last piece arrives during step, flush it on the next frame too.
        let pending = !self.load.settled();
        if !self.applied {
            step()?;
            self.applied = !pending;
        }
        Ok(Frame { pending, waited, missing: self.load.missing() })
    }
}

impl Frame {
    pub(super) fn report(&self, missing: &mut Value) {
        if self.pending {
            missing["avatar"] = json!("pending");
        }
        for line in &self.missing {
            // An engine error may contain transport details. Only report IDs and known statuses.
            let parsed = line.split_once(": ").and_then(|(piece, reason)| {
                let (kind, id) = piece.split_once(' ')?;
                if kind.is_empty() || !kind.bytes().all(|b| b.is_ascii_alphanumeric()) {
                    return None;
                }
                Some((kind.ends_with("Animation"), id.parse::<u64>().ok()?, reason))
            });
            let Some((animation, id, reason)) = parsed else {
                if !self.pending {
                    missing["avatar"] = json!("unavailable");
                }
                continue;
            };
            let reason = reason.strip_prefix("temporary ").unwrap_or(reason);
            let status = reason.strip_prefix("http ").and_then(|s| s.parse::<u16>().ok())
                .filter(|s| (100..600).contains(s));
            let key = match status {
                Some(code) => format!("http_{code}"),
                None if reason == "still on its way" && self.pending => "pending".into(),
                _ => "unavailable".into(),
            };
            // A missing motion clip does not remove a visible part of the avatar.
            let list = if animation {
                &mut missing["avatar_animations"][key]
            } else {
                &mut missing["assets"]["avatar"][key]
            };
            if let Some(ids) = list.as_array_mut() {
                ids.push(json!(id));
            } else {
                *list = json!([id]);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use kiu_core::{InstanceBuilder, io};
    use kiu_engine::assets::{AssetBudget, AssetBytes, AssetFailure, AssetKind, AssetRequest, AssetScope, AssetSource, AssetStores};
    use kiu_engine::Avatar;
    use std::sync::Arc;
    use std::time::Instant;

    struct Catalog;

    impl AssetSource for Catalog {
        fn fetch(&self, request: AssetRequest, _: Instant) -> AssetBytes {
            if request.key.kind != AssetKind::Other || request.key.id != 71 {
                return Err(AssetFailure::Permanent { status: 403 });
            }
            let shirt = br#"<roblox version="4"><Item class="Shirt" referent="s"><Properties>
                <Content name="ShirtTemplate"><url>rbxassetid://72</url></Content>
            </Properties></Item></roblox>"#;
            Ok(Arc::from(&shirt[..]))
        }
    }

    fn run(account_id: u64) -> Arc<AssetRun> {
        // The engine looks for an installed Studio once per process, and an avatar is the first to ask.
        super::super::seal_test_engine();
        let scope = AssetScope { account_id, workspace: [0; 32], place_id: 0, universe_id: 0 };
        let budget = AssetBudget { ram_bytes: 1 << 20, disk_bytes: 0 };
        let pool = AssetStores::new(scope, std::env::temp_dir(), budget);
        let source = (account_id != 0).then(|| Arc::new(Catalog) as Arc<dyn AssetSource>);
        Arc::new(pool.begin(scope, source).unwrap())
    }

    fn local(name: &str, files: &Files) -> Result<(Avatar, Vec<kiu_avatar::Missing>), String> {
        let mut info = kiu_avatar::AvatarInfo::default_for(kiu_avatar::Rig::R6);
        info.assets = vec![(70, "Pants".into()), (71, "Shirt".into())];
        let loaded = kiu_avatar::load_look(info, name, files)?;
        let actor = Avatar {
            dom: loaded.dom, other: loaded.other, info: loaded.info,
            animations: Default::default(), r15: false,
        };
        Ok((actor, loaded.missing))
    }

    fn sample() -> Doc {
        let mut doc = Doc::new(io::new_place(false));
        let starter = doc.service("StarterPlayer").unwrap();
        doc.set_prop(starter, "LoadCharacterAppearance", Some(Variant::Bool(true)));
        let players = doc.service("Players").unwrap();
        let player = doc.create("Player", players);
        let actor = doc.create("Model", doc.service("Workspace").unwrap());
        let root = doc.insert_builder(InstanceBuilder::new("Part").with_name("HumanoidRootPart"), actor);
        let pose = rbx_types::CFrame::new(rbx_types::Vector3::new(0., 3., 0.), rbx_types::Matrix3::identity());
        doc.set_prop(root, "CFrame", Some(Variant::CFrame(pose)));
        doc.set_prop(player, "Character", Some(Variant::Ref(actor)));
        doc
    }

    fn view() -> ViewportCull {
        let mut camera = kiu_render::Camera { position: glam::Vec3::new(0., 3., 12.), ..Default::default() };
        camera.look_at(glam::Vec3::new(0., 3., 0.));
        ViewportCull::for_camera(&camera, [640, 480])
    }

    #[test]
    fn guest_never_asks_for_an_account_even_when_simulating_a_real_user() {
        let run = run(0);
        assert!(Session { account: 0, run: &run }.appearance("Simulated", 100).is_none());
    }

    #[test]
    fn the_game_can_disable_appearance_or_provide_a_character() {
        let mut doc = sample();
        let starter = doc.service("StarterPlayer").unwrap();
        doc.set_prop(starter, "LoadCharacterAppearance", Some(Variant::Bool(false)));
        assert!(!visible(&doc, view(), |_| true));
        doc.set_prop(starter, "LoadCharacterAppearance", Some(Variant::Bool(true)));
        assert!(visible(&doc, view(), |_| true));
        doc.insert_builder(InstanceBuilder::new("Model").with_name("StarterCharacter"), starter);
        assert!(!visible(&doc, view(), |_| true));
    }

    #[test]
    fn swapping_the_character_by_script_stops_waiting_for_the_old_outfit() {
        let mut doc = sample();
        let original = character(&doc).unwrap();
        let player = doc.find_child_of_class(doc.service("Players").unwrap(), "Player").unwrap();
        let wears = |actor| actor == original;
        assert!(visible(&doc, view(), wears));
        let replacement = doc.create("Model", doc.service("Workspace").unwrap());
        let root = doc.insert_builder(InstanceBuilder::new("Part").with_name("HumanoidRootPart"), replacement);
        let pose = rbx_types::CFrame::new(rbx_types::Vector3::new(0., 3., 0.), rbx_types::Matrix3::identity());
        doc.set_prop(root, "CFrame", Some(Variant::CFrame(pose)));
        doc.set_prop(player, "Character", Some(Variant::Ref(replacement)));
        assert!(!visible(&doc, view(), wears));
        assert!(visible(&doc, view(), |actor| actor == replacement));
    }

    #[test]
    fn a_refused_piece_does_not_remove_the_shirt_or_change_the_simulated_user() {
        let run = run(42);
        let mut frame = Frame::default();
        let id = Session { account: 42, run: &run }.identity("Local", -7, |account, name, files| {
            assert_eq!(account, 42);
            let (avatar, missing) = local(name, &files).unwrap();
            assert!(avatar.dom.descendants().any(|item| item.class.as_str() == "Shirt"));
            frame.missing = missing.iter().map(ToString::to_string).collect();
            AvatarLoad::from(Arc::new(avatar))
        }).unwrap();
        assert_eq!((id.user_id, id.name.as_str()), (-7, "Local"));
        let mut missing = json!({});
        frame.report(&mut missing);
        assert_eq!(missing["assets"]["avatar"], json!({"http_403":[70]}));
        let mut camera = Camera::new(id.avatar.unwrap());
        assert!(camera.load.wait_until(Instant::now()));
        assert!(!camera.frame(Duration::ZERO, || Ok(0)).unwrap().pending);
        assert!(!camera.frame(Duration::ZERO, || panic!()).unwrap().pending);
    }

    #[test]
    fn consecutive_sessions_acquire_new_appearances() {
        let mut accounts = Vec::new();
        for principal in [7, 8] {
            let run = run(principal);
            let player = Session { account: principal, run: &run }.identity("Local", 33, |account, _, files| {
                accounts.push(account);
                AvatarLoad::from(Arc::new(local("Local", &files).unwrap().0))
            }).unwrap();
            assert!(player.avatar.unwrap().settled());
            run.close();
        }
        assert_eq!(accounts, [7, 8]);
    }

    #[test]
    fn rejected_animations_are_informational_but_a_missing_shirt_still_blocks_comparison() {
        let mut shot = json!({
            "ui_pending":0, "fonts_pending":false, "sky_missing":false, "assets_pending":0,
            "missing":{"meshes":0, "textures":0, "loading":0, "pending":0},
        });
        Frame {
            missing: vec!["IdleAnimation 21: http 422".into(), "WalkAnimation 22: http 422".into()],
            ..Frame::default()
        }.report(&mut shot["missing"]);
        assert_eq!(shot["missing"]["avatar_animations"], json!({"http_422":[21,22]}));
        assert!(shot["missing"].get("assets").is_none());
        assert!(super::super::visual::complete(&shot));
        Frame {
            missing: vec!["Shirt 23: http 422".into()],
            ..Frame::default()
        }.report(&mut shot["missing"]);
        assert_eq!(shot["missing"]["assets"]["avatar"], json!({"http_422":[23]}));
        assert!(!super::super::visual::complete(&shot));
    }

    #[test]
    fn a_timeout_reports_only_the_missing_ids_and_never_transport_details() {
        let mut missing = json!({});
        Frame {
            pending: true,
            missing: vec!["HairAccessory 11: still on its way".into(), "Bag 4: http 403 extra details".into()],
            ..Frame::default()
        }.report(&mut missing);
        assert_eq!(missing, json!({"avatar":"pending","assets":{"avatar":{"pending":[11],"unavailable":[4]}}}));
        let mut missing = json!({});
        Frame { missing: vec!["transport failure".into()], ..Frame::default() }.report(&mut missing);
        assert_eq!(missing, json!({"avatar":"unavailable"}));
    }
}
