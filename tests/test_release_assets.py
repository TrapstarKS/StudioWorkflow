import unittest

from studioworkflow import play_assets


class AssetFailureNames(unittest.TestCase):
    def test_visible_and_saved_failures_hide_credential_names(self):
        for name in ("Hud.Password", "Hud.Api.Key", "Hud.Authorization", "Hud." + "a" * 31 + "7"):
            for visible in (False, True):
                with self.subTest(name=name, visible=visible):
                    row = {"id": 3, "reason": "timeout", "where": name}
                    play_assets._sample(row, visible=visible)
                    self.assertEqual(row["where"], "(redacted)")
