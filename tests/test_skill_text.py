"""What an agent reads before it works in a game folder: short, true to the tools, and safe."""

import re
import unittest
from pathlib import Path

from studioworkflow import mcp, mcp_tools


ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "studioworkflow/skill"
CORE = (SKILL / "SKILL.md").read_text(encoding="utf-8")
PAGES = {page.name: page.read_text(encoding="utf-8") for page in sorted((SKILL / "pages").glob("*.md"))}
SETUP = (ROOT / "studioworkflow/claude/setup.md").read_text(encoding="utf-8")
TEXTS = {"SKILL.md": CORE, "setup.md": SETUP, **PAGES}


def flat(text):
    return " ".join(text.split())


class SkillTextTest(unittest.TestCase):
    def test_the_core_the_pages_and_the_instructions_stay_short(self):
        self.assertLessEqual(len(CORE), 7000)
        self.assertLessEqual(sum(map(len, PAGES.values())), 30_000)
        for name, text in PAGES.items():
            with self.subTest(page=name):
                self.assertLessEqual(len(text), 6000)
        # Claude Code cuts the instructions of a server at 2048 characters.
        self.assertLessEqual(len(mcp.INSTRUCTIONS), 1900)
        self.assertLessEqual(len(mcp_tools.INSTRUCTIONS), 1900)

    def test_a_task_has_one_short_way_that_says_when_to_stop(self):
        lines = re.findall(r"(?m)^\d\. \*\*(.+?)\.\*\* (.+)$", CORE.split("## The shortest way")[1].split("\n## ")[0])
        self.assertEqual([name for name, _ in lines], ["Edit scripts", "New scripts", "Interface or behavior", "Instances",
                                                       "Read a place or model", "Save"])
        for name, text in lines:
            with self.subTest(task=name):
                self.assertTrue("**Done:**" in text or name == "Read a place or model")
                self.assertNotIn("verify_sync", text)
                self.assertNotIn("pages/", text)

    def test_nobody_is_told_to_check_twice_or_to_ask_twice(self):
        for text in (CORE, mcp.INSTRUCTIONS):
            self.assertRegex(flat(text), r"status(\(mode=\"health\", place=ALIAS\)`)? once")
            self.assertRegex(flat(text), r"no verify_sync or saved after it|`verify_sync` or `check_syntax` around a `finish`")
        self.assertIn("do not ask again", CORE)
        self.assertIn("Publishing, takeover, closing Studio, stopping a Play, live player data and Robux are approved each time", CORE)
        for text in (mcp.INSTRUCTIONS, mcp_tools.INSTRUCTIONS):
            self.assertIn("already given for this work counts, except to publish, take over, close Studio, stop a Play, "
                          "change live data or spend Robux", text)

    def test_done_is_never_said_of_an_answer_that_proves_less(self):
        done = dict(re.findall(r"(?m)^\d\. \*\*(.+?)\.\*\* .*?\*\*Done:\*\* (.+)$", CORE))
        # An older bridge can say applied before the place was seen with this text.
        self.assertIn('`verdict: "in_place"`', done["Edit scripts"])
        self.assertIn("`delivery.status` is not `partial`", done["Instances"])
        # A save by Studio has no receipt_confirmed, and the read that stands in for a save says read_only.
        self.assertIn("without `receipt_confirmed: false` or `read_only: true`", done["Save"])
        self.assertNotIn("receipt_confirmed: true", done["Save"])

    def test_the_safety_rules_reach_an_agent_that_opens_nothing_else(self):
        for name, text in (("skill", CORE), ("long list", mcp.INSTRUCTIONS), ("short list", mcp_tools.INSTRUCTIONS)):
            text = flat(text).replace("**", "")
            with self.subTest(text=name):
                self.assertIn("Never repeat a write whose result is unknown", text)
                self.assertRegex(text, r"[Cc]onfirm(=|: )true`? only for")
                self.assertRegex(text, r"(Never|not) stop (a )?Play")
                self.assertRegex(text, r"(user approval for|user's approval of|need the user's permission)")
                self.assertRegex(text, r"does not save")
        self.assertIn("never take_over a Studio the user works in", mcp.INSTRUCTIONS)
        self.assertIn("A save is not a publication", CORE)
        self.assertIn("Never send it again, by any way", PAGES["save.md"])

    def test_every_tool_and_field_named_here_exists(self):
        known = {name for spec in mcp.TOOLS.values() for name in spec[2]} | set(mcp.TOOLS)
        sources = [*(ROOT / "studioworkflow").glob("*.py"), *(ROOT / "tc/src").glob("*.rs"),
                   *(ROOT / "tools/src").rglob("*.rs")]
        said = set(re.findall(r"\w+", "\n".join(path.read_text(encoding="utf-8") for path in sources)))
        for name, text in TEXTS.items():
            for word in {word for code in re.findall(r"`([^`\n]+)`", text) for word in re.findall(r"[a-z]+(?:_[a-z]+)+", code)}:
                with self.subTest(page=name, word=word):
                    self.assertTrue(word in known or word in said)

    def test_every_call_written_here_is_accepted(self):
        for name, text in {**TEXTS, "workflow.md": (ROOT / "docs/workflow.md").read_text(encoding="utf-8")}.items():
            for tool, arguments in re.findall(r"\b([a-z_]+)\(([a-z_]+=[^)]*)\)", text):
                if tool not in mcp.TOOLS:
                    continue
                fields = mcp.TOOLS[tool][2]
                with self.subTest(page=name, call=f"{tool}({arguments})"):
                    self.assertLessEqual(set(re.findall(r"(?:^|, ?)([a-z_]+)=", arguments)), set(fields))
                    for action in re.findall(r'action="([a-z_]+)"', arguments):
                        self.assertIn(action, fields["action"]["enum"])

    def test_no_sentence_is_in_two_places(self):
        seen = {}
        for name, text in TEXTS.items():
            for sentence in {part.strip(" -|") for part in re.split(r"(?<=[.:]) |\n", text)}:
                if len(sentence) > 60:
                    self.assertNotIn(sentence, seen, f"{name} repeats {seen.get(sentence)}")
                    seen[sentence] = name


if __name__ == "__main__":
    unittest.main()
