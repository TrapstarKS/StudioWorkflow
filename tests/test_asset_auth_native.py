"""Native refusals must happen before Studio discovery or rendering."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

if __package__:
    from .test_play_binary import native_play_binary
else:
    from test_play_binary import native_play_binary


class NativeAssetPolicy(unittest.TestCase):
    def setUp(self):
        self.binary = native_play_binary()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.invalid = self.root / "cópia local.rbxlx"
        self.invalid.write_text("invalid disposable fixture", encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items()
                    if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
        self.env.update(dict.fromkeys(("TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "LOCALAPPDATA",
                                       "APPDATA", "KIUSTUDIO_STUDIO_DIR"), str(self.root)))

    def refusal(self, request, *args):
        result = subprocess.run([str(self.binary), *args], cwd=self.root, env=self.env,
                                input=json.dumps(request), text=True, capture_output=True,
                                encoding="utf-8", timeout=10)
        self.assertEqual(result.returncode, 1)
        answer = json.loads(result.stdout)
        self.assertEqual(set(answer), {"error"})
        self.assertNotIn("discard-me", result.stdout + result.stderr)
        self.assertFalse(list(self.root.glob("studioworkflow-play-*")))
        return answer["error"]

    def test_opt_in_needs_exact_mode_and_explicit_cli_value(self):
        for invalid in (None, False, True, 1, "Studio", {"other": "discard-me"}):
            with self.subTest(invalid=invalid):
                self.assertIn("asset_auth", self.refusal({"asset_auth": invalid}))
        for args in [("--asset-auth",), ("--asset-auth", "discard-me"), ("--asset-auth", "studio", "extra")]:
            self.assertIn("usage", self.refusal({}, *args))
        self.assertIn("usage", self.refusal({"asset_auth": False}, "--asset-auth", "studio"))
        self.assertIn("file is required", self.refusal({}, "--asset-auth", "studio"))

    def test_refuse_game_http_and_seeds_before_profile_reset(self):
        profile = self.root / "profile"
        sentinel = profile / "data" / "keep"
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"local")
        for option in ({"allow_http": True}, {"seed_from_real": True}, {"seed": [{}]}):
            request = {"file": str(self.invalid), "asset_auth": "studio", "profile_dir": str(profile),
                       "reset_profile": True, **option}
            self.assertIn("asset_auth", self.refusal(request))
            self.assertEqual(sentinel.read_bytes(), b"local")
            self.assertFalse((profile / ".lock").exists())

    def test_studio_alias_conflicts_and_extra_native_arguments(self):
        self.assertIn("file is required", self.refusal({"asset_account": "studio"}))
        self.assertIn("file is required", self.refusal({}, "--asset-account", "studio"))
        self.assertIn("file is required", self.refusal({"asset_auth": "studio", "asset_account": "studio"}))
        for alias in (False, "discard-me", None):
            self.assertIn("conflicts", self.refusal({"asset_auth": "studio", "asset_account": alias}))
        self.assertIn("usage", self.refusal({}, "--asset-auth", "studio", "--asset-account", "discard-me"))
        self.assertIn("usage", self.refusal({}, "--seed-assets", "--seed-assets"))

    def test_seed_assets_probe_and_invalid_saved_file(self):
        flags = ("--seed-assets", "--asset-auth", "studio")
        self.assertEqual(self.refusal({"steps": []}, *flags),
                         "seed_assets requires only file and asset_auth studio")
        self.assertIn("seed_assets", self.refusal({"file": str(self.invalid)}, "--seed-assets"))
        for auth in ("asset_account", "asset_auth"):
            self.assertIn("cannot read", self.refusal({"file": str(self.invalid), auth: "studio"}, *flags))
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_seed_assets_cannot_start_play_accept_overlays_or_trust_user_place_ids(self):
        profile = self.root / "profile"
        for key, value in (("user", "discard-me"), ("profile_dir", str(profile)), ("allow_http", True),
                           ("steps", [{"capture": True}]), ("probe", "discard-me"), ("seed", []),
                           ("local_scripts", str(self.root)), ("place_id", 1), ("universe_id", 1),
                           ("capture_dir", str(self.root)), ("replication_v1", {})):
            with self.subTest(option=key):
                self.assertIn("seed_assets requires only", self.refusal(
                    {"file": str(self.invalid), key: value}, "--seed-assets", "--asset-auth", "studio"))
        self.assertFalse(profile.exists())
        self.assertFalse(list(self.root.glob("*.png")))

    def test_capability_probes_keep_their_exact_answers(self):
        self.assertEqual(self.refusal({"asset_auth": None}), "asset_auth must be studio or omitted")
        self.assertEqual(self.refusal({"asset_auth": "studio", "asset_limit": 0}),
                         "asset_limit must be an integer from 1 to 16384")

    def test_limit_place_identity_and_reset_are_checked_before_the_place_is_read(self):
        plain = {"file": str(self.invalid)}
        base = {**plain, "asset_auth": "studio"}
        for limit in (0, 16385, -1, 1.5, "8", True, None, [8]):
            with self.subTest(asset_limit=limit):
                self.assertEqual(self.refusal({**base, "asset_limit": limit}),
                                 "asset_limit must be an integer from 1 to 16384")
        for place in (0, -1, 1.5, "1", True, None, 2**63):
            with self.subTest(asset_place_id=place):
                self.assertEqual(self.refusal({**base, "asset_place_id": place}),
                                 "asset_place_id must be a positive integer")
        for reset in (0, 1, "true", None, []):
            for request in (base, plain):
                with self.subTest(reset_failed_assets=reset, authorized=request is base):
                    self.assertEqual(self.refusal({**request, "reset_failed_assets": reset}),
                                     "reset_failed_assets must be true or false")
        for field in ("asset_limit", "asset_place_id"):
            self.assertEqual(self.refusal({**plain, field: 1}), field + " requires asset_auth studio")
        # A list of ids belongs to seed_assets: a Play asks only for what it comes to need.
        self.assertEqual(self.refusal({**base, "ids": [1]}), "asset_auth accepts only native Play options")
        accepted = {**base, "asset_limit": 16384, "asset_place_id": 2**63 - 1, "reset_failed_assets": True}
        self.assertEqual(self.refusal(accepted), "cannot read saved place")
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_seed_selection_only_narrows_and_is_checked_before_the_place_is_read(self):
        flags = ("--seed-assets", "--asset-auth", "studio")
        base = {"file": str(self.invalid)}
        many = list(range(1, 16386))
        for ids in ([], [0], [-1], [1.5], ["1"], [True], [None], 1, "1", None, {"1": 1}, [2**63], many):
            with self.subTest(ids=len(ids) if ids is many else ids):
                self.assertEqual(self.refusal({**base, "ids": ids}, *flags),
                                 "ids must list 1 to 16384 positive asset ids")
        for option, error in (({"asset_limit": 0}, "asset_limit must be an integer from 1 to 16384"),
                              ({"asset_place_id": 0}, "asset_place_id must be a positive integer"),
                              ({"reset_failed_assets": "yes"}, "reset_failed_assets must be true or false")):
            with self.subTest(option=option):
                self.assertEqual(self.refusal({**base, **option}, *flags), error)
        # The host turns a failure log into ids. The native tool takes no log, address or account.
        for key, value in (("from_run", "run-" + "0" * 24), ("url", "https://example.invalid/discard-me"),
                           ("source", "saved"), ("account", 1)):
            with self.subTest(option=key):
                self.assertIn("seed_assets requires only", self.refusal({**base, key: value}, *flags))
        accepted = {**base, "ids": [1, 2, 2**63 - 1], "asset_limit": 16384, "asset_place_id": 7,
                    "reset_failed_assets": False}
        self.assertIn("cannot read", self.refusal(accepted, *flags))
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_asset_choice_options_are_checked_before_the_place_is_read(self):
        flags = ("--seed-assets", "--asset-auth", "studio")
        plain = {"file": str(self.invalid)}
        base = {**plain, "asset_auth": "studio"}
        cases = (
            ("asset_bytes", (0, 2**31 + 1, -1, 1.5, "1", True, None),
             "asset_bytes must be an integer from 1 to 2147483648"),
            ("asset_timeout", (0, 901, 1.5, "30", None), "asset_timeout must be an integer from 1 to 900"),
            ("follow_requires", (2, -1, "1", True, None), "follow_requires must be an integer from 0 to 1"),
            ("asset_rest", ("Lazy", "", 1, None, ["lazy"]), "asset_rest must be one of lazy, skip, all"),
            ("asset_cache", ("USE", 1, True, None), "asset_cache must be one of use, refresh, off"),
            ("asset_scope", ("static", 1, None), "asset_scope must be one of saved_static, place"),
            ("preload_ui", (0, 1, "true", None), "preload_ui must be true or false"),
            ("asset_paths", ([], "StarterGui", None, ["A"] * 129), "asset_paths needs 1 to 128 saved instance paths"),
            ("asset_paths", ([1], ["A.B/C"], ["A\\B"], ["A\nB"], ["a" * 513], ["é" * 257]),
             "asset_paths needs . or / paths of at most 512 UTF-8 bytes each"),
            ("asset_paths", ([""], ["A..B"], ["/A"], ["A/ B"], ["A/B", "A.B"]),
             "asset_paths cannot contain empty or padded segments or duplicate paths"),
            ("asset_rest", ("skip",), "asset_rest=skip requires asset_paths"),
        )
        for field, values, error in cases:
            for index, value in enumerate(values):
                with self.subTest(field=field, index=index):
                    self.assertEqual(self.refusal({**base, field: value}), error)
                    self.assertEqual(self.refusal({**base, field: value}, *flags), error)
        for field in ("asset_paths", "asset_rest", "asset_bytes", "asset_timeout", "asset_cache", "asset_scope",
                      "follow_requires", "preload_ui"):
            self.assertEqual(self.refusal({**plain, field: 1}), field + " requires asset_auth studio")
        accepted = {**base, "asset_paths": ["StarterGui/Hud", "ReplicatedStorage.UI"], "asset_rest": "skip",
                    "asset_bytes": 2**31, "asset_timeout": 900, "asset_cache": "refresh", "asset_scope": "place",
                    "follow_requires": 1, "preload_ui": True}
        self.assertEqual(self.refusal(accepted), "cannot read saved place")
        self.assertIn("cannot read", self.refusal({**accepted, "ids": [1]}, *flags))
        # A seed has to store what it downloads.
        self.assertEqual(self.refusal({**base, "asset_cache": "off"}, *flags),
                         "seed_assets needs asset_cache use or refresh")
        self.assertEqual(self.refusal({**base, "asset_cache": "off", "preload_ui": False}), "cannot read saved place")
        self.assertFalse((self.root / ".studio-workflow").exists())

    def test_refuse_ambiguous_paths_before_reading_the_place(self):
        for name in ("../sample.rbxl", "invalid.txt", "missing.rbxl", str(self.root)):
            self.assertIn("asset_auth", self.refusal({"asset_auth": "studio", "file": name}))

    def test_linked_place_is_never_an_authorization_source(self):
        link = self.root / "linked.rbxlx"
        try:
            link.symlink_to(self.invalid)
        except (NotImplementedError, OSError):
            if os.name != "nt":
                raise
            # Unprivileged Windows hosts may prohibit symlink creation.
            self.assertIn("asset_auth", self.refusal({"asset_auth": "studio", "file": "copy.rbxl:stream.rbxl"}))
        else:
            self.assertIn("asset_auth", self.refusal({"asset_auth": "studio", "file": str(link)}))

    def test_explicit_player_reaches_document_load_without_a_gpu_or_identity_lookup(self):
        request = {"user": -14, "file": str(self.invalid), "steps": [{"capture": True}],
                   "capture_dir": str(self.root), "asset_auth": "studio"}
        self.assertIn("cannot read", self.refusal(request))
        for option in ({"players": 2}, {"profile_dir": str(self.root)}, {"reset_profile": True}):
            self.assertIn("captures", self.refusal({**request, **option}))

    def test_replication_rejects_auth_even_inside_the_versioned_request(self):
        for request in ({"asset_auth": "studio", "replication_v1": {}},
                        {"replication_v1": {"asset_auth": "studio"}}):
            self.assertIn("replication", self.refusal(request))

    def test_video_schedule_precedes_studio_access_and_device_startup(self):
        request = {"file": str(self.invalid), "capture_dir": str(self.root), "user": -1,
                   "steps": [{"capture": {"video": True, "duration": 21.6, "fps": 60}}]}
        flags = ("--asset-auth", "studio")
        self.assertIn("cannot read saved place", self.refusal(request, *flags))
        self.assertIn("mode=play", self.refusal(dict(request, mode="edit"), *flags))
        self.assertIn("asset_auth", self.refusal(dict(request, allow_http=True), *flags))
        for key in ("fps", "duration", "video"):
            self.assertIn("steps[].capture", self.refusal({**request, key: 1}, *flags))
        for options, reason in (({"every": 0.12}, "Remove every"), ({"times": 1296}, "duration"),
                                ({"optional": True}, "non-optional")):
            with self.subTest(options=options):
                steps = [dict(request["steps"][0], **options)]
                self.assertIn(reason, self.refusal(dict(request, steps=steps), *flags))
        self.assertIn("pixels", self.refusal(dict(request, device="1920x1080"), *flags))
        self.assertFalse(list(self.root.glob("*.png")))
        self.assertFalse((self.root / ".studio-workflow").exists())
