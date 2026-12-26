import unittest

from studioworkflow import play_options


class PlayOptionsTests(unittest.TestCase):
    def test_options_only_copy_supplied_host_fields(self):
        host = dict(worker="dedicated", task="hud.v2_1-A", queue_wait=0, baseline="1a" * 16,
                    sheet=True, save_report=False, script_root="src/Files", create_folders=True)
        request = dict(host, file="test.rbxl", steps=[{"capture": True}], validate_only=True, other="ignored")
        self.assertEqual(set(play_options.FIELDS), host.keys())
        play_options.validate(request)
        result = play_options.options(request)
        self.assertEqual(result, host)
        result.clear()
        self.assertEqual(play_options.options(request), host)
        self.assertEqual(play_options.options({"file": "test.rbxl"}), {})

    def test_start_only_even_for_explicit_defaults(self):
        defaults = dict(worker="auto", task="a", queue_wait=0, baseline="0" * 32, sheet=False, save_report=False,
                        script_root="src", create_folders=False)
        for operation in ({"run_id": "last"}, {"report_offset": 0}, {"cancel": True}, {"replication": {}}):
            play_options.validate(operation)
            for key, value in defaults.items():
                with self.subTest(operation=operation, key=key), self.assertRaisesRegex(ValueError, key):
                    play_options.validate({**operation, key: value})

    def test_worker_and_queue(self):
        for wait in (0, .05, 600):
            play_options.validate({"worker": "auto", "queue_wait": wait})
        for wait in (-.1, 600.01, float("nan"), float("inf"), "1", True, None, []):
            with self.subTest(wait=wait), self.assertRaisesRegex(ValueError, "queue_wait"):
                play_options.validate({"queue_wait": wait})
        for worker in ("", "pool", "Auto", None, True, {}):
            with self.subTest(worker=worker), self.assertRaisesRegex(ValueError, "worker"):
                play_options.validate({"worker": worker})

    def test_strict_flags(self):
        for field in ("sheet", "save_report", "create_folders"):
            for value in (None, 0, 1, "false", []):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    play_options.validate({field: value})

    def test_identifiers(self):
        self.assertEqual(play_options.validate_task("7" * 64), "7" * 64)
        for task in ("", "..", "../a", "a b", "A\n", "a" * 65, None, False):
            with self.subTest(task=task), self.assertRaisesRegex(ValueError, "task"):
                play_options.validate({"task": task})
        for value in ("a" * 31, "0" * 33, "A" * 32, "../" + "a" * 32, "a" * 32 + "\n", None, True):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "baseline"):
                play_options.validate({"baseline": value})

    def test_sheet_needs_a_capture(self):
        for steps in ([], [{}], [{"wait": 1}], None, "capture"):
            with self.subTest(steps=steps), self.assertRaisesRegex(ValueError, "sheet"):
                play_options.validate({"sheet": True, "steps": steps})
        play_options.validate({"sheet": True, "steps": [{"wait": 1}, {"capture": {}}]})

    def test_script_sources_before_and_after_resolution(self):
        for source in (True, ["Workspace/Main.server.luau"]):
            play_options.validate({"create_folders": True, "local_scripts": source})
            with self.assertRaisesRegex(ValueError, "script_root"):
                play_options.validate({"script_root": "src", "local_scripts": source})
        with self.assertRaisesRegex(ValueError, "create_folders"):
            play_options.validate({"create_folders": True, "local_scripts": False})
        play_options.validate({"script_root": "src", "local_scripts": False})
        with self.assertRaisesRegex(ValueError, "script_root"):
            play_options.validate({"script_root": "src"}, resolved=True)
        play_options.validate({"script_root": "src", "local_scripts": "C:/workspace/src"}, resolved=True)

    def test_script_root_syntax_is_platform_independent(self):
        for path in ("src", "workspace/Files", r"C:\workspace\src", "/workspace/src"):
            self.assertEqual(play_options.validate_script_root(path), path)
        for path in ("", " ", ".", "../src", "a/../b", "a\\..\\b", "C:src", "//server/share",
                     r"/\server\share\dir", r"\\?\C:\src", "src\x00", "src.", "a /b", "src:dir",
                     "a" * 4097, None, False):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "script_root"):
                play_options.validate({"script_root": path})
