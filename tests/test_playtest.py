import io
import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock
import zlib

from studioworkflow import mcp, packages, playtest, studio
from studioworkflow.bridge import lock_file

if __package__:
    from .test_play_binary import native_play_binary
else:
    from test_play_binary import native_play_binary

# A Script that saves a per-player visit counter in a DataStore, warns, errors and tries HTTP to this machine.
PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties><string name="Name">Workspace</string></Properties></Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
  <Item class="HttpService" referent="H"><Properties><string name="Name">HttpService</string><bool name="HttpEnabled">true</bool></Properties></Item>
  <Item class="ServerScriptService" referent="S"><Properties><string name="Name">ServerScriptService</string></Properties>
    <Item class="Script" referent="M"><Properties><string name="Name">Main</string><ProtectedString name="Source"><![CDATA[local Players = game:GetService("Players")
local store = game:GetService("DataStoreService"):GetDataStore("Counter")
print("server started")
warn("a warning")
local function onPlayer(player)
    local value = store:UpdateAsync("player_" .. player.UserId, function(old) return (old or 0) + 1 end)
    print("visits", player.Name, player.UserId, value)
    workspace:SetAttribute("Visits", value)
end
Players.PlayerAdded:Connect(onPlayer)
for _, p in Players:GetPlayers() do task.spawn(onPlayer, p) end
task.delay(0.2, function() error("deliberate failure") end)
local ok, err = pcall(function() return game:GetService("HttpService"):GetAsync("http://127.0.0.1:1/") end)
print("http", ok, err)
]]></ProtectedString></Properties></Item>
  </Item>
</roblox>
"""

PROBE = 'while workspace:GetAttribute("Visits") == nil do task.wait(0.1) end\nreturn workspace:GetAttribute("Visits")'

# The game of the scripted runs: a Reroll button that fires a remote, and a roll counter that is saved.
SCRIPTED_PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties><string name="Name">Workspace</string></Properties></Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
  <Item class="ReplicatedStorage" referent="R"><Properties><string name="Name">ReplicatedStorage</string></Properties>
    <Item class="RemoteEvent" referent="E1"><Properties><string name="Name">Reroll</string></Properties></Item>
    <Item class="RemoteEvent" referent="E2"><Properties><string name="Name">Gift</string></Properties></Item>
  </Item>
  <Item class="ServerScriptService" referent="S"><Properties><string name="Name">ServerScriptService</string></Properties>
    <Item class="Script" referent="M"><Properties><string name="Name">Main</string><ProtectedString name="Source"><![CDATA[local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")
local store = game:GetService("DataStoreService"):GetDataStore("Rolls")
local TRAITS = { "Swift", "Tough", "Lucky" }

local function onPlayer(player)
    player:SetAttribute("Rolls", store:GetAsync("rolls_" .. player.UserId) or 0)
    player:SetAttribute("Trait", "None")
    player:SetAttribute("Gems", 100)
end

Players.PlayerAdded:Connect(onPlayer)
for _, player in Players:GetPlayers() do
    task.spawn(onPlayer, player)
end
ReplicatedStorage.Reroll.OnServerEvent:Connect(function(player)
    local rolls = player:GetAttribute("Rolls") + 1
    player:SetAttribute("Rolls", rolls)
    player:SetAttribute("Trait", TRAITS[rolls % #TRAITS + 1])
    store:SetAsync("rolls_" .. player.UserId, rolls)
end)
ReplicatedStorage.Gift.OnServerEvent:Connect(function(player, target, amount)
    if amount > player:GetAttribute("Gems") then
        error("not enough gems")
    end
    player:SetAttribute("Gems", player:GetAttribute("Gems") - amount)
    target:SetAttribute("Gems", target:GetAttribute("Gems") + amount)
end)
workspace:SetAttribute("Wave", 0)
task.spawn(function()
    while true do
        task.wait(30)
        workspace:SetAttribute("Wave", workspace:GetAttribute("Wave") + 1)
    end
end)
]]></ProtectedString></Properties></Item>
  </Item>
  <Item class="StarterPlayer" referent="SP"><Properties><string name="Name">StarterPlayer</string></Properties>
    <Item class="StarterPlayerScripts" referent="SPS"><Properties><string name="Name">StarterPlayerScripts</string></Properties>
      <Item class="LocalScript" referent="L"><Properties><string name="Name">Hud</string><ProtectedString name="Source"><![CDATA[local Players = game:GetService("Players")
local ReplicatedStorage = game:GetService("ReplicatedStorage")

local hud = Instance.new("ScreenGui")
hud.Name = "Hud"
hud.ResetOnSpawn = false
hud.Parent = Players.LocalPlayer:WaitForChild("PlayerGui")

local function button(name, text, x, y, width)
    local item = Instance.new("TextButton")
    item.Name = name
    item.Text = text
    item.Position = UDim2.fromOffset(x, y)
    item.Size = UDim2.fromOffset(width, 40)
    item.Parent = hud
    return item
end

button("RerollButton", "Reroll", 20, 20, 140).Activated:Connect(function()
    ReplicatedStorage.Reroll:FireServer()
end)
button("Wide", "Wide", 700, 200, 200)
]]></ProtectedString></Properties></Item>
    </Item>
  </Item>
</roblox>
"""


def completed(payload, returncode=0, stderr=""):
    return SimpleNamespace(returncode=returncode, stdout=json.dumps(payload), stderr=stderr)


def disposable_studio(root):
    directory = root.resolve() / "temporary-studio"
    (directory / "content" / "fonts").mkdir(parents=True)
    return str(directory)


def black_png(size):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    rows = bytes((1 + 3 * size) * size)  # Filter byte and RGB pixels per row.
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def default_content(studio_dir):
    """The two files a character and a text ask of Studio by default: the face and the font."""
    content = Path(studio_dir) / "content"
    (content / "textures").mkdir()
    (content / "textures" / "face.png").write_bytes(black_png(1))
    for font in (Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf",
                 Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
                 Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")):
        if font.is_file():
            (content / "fonts" / "default.ttf").write_bytes(font.read_bytes())
            (content / "fonts" / "families").mkdir()
            (content / "fonts" / "families" / "LegacyArial.json").write_text(json.dumps({
                "name": "Default", "faces": [{"name": "Regular", "weight": 400, "style": "normal",
                                              "assetId": "rbxasset://fonts/default.ttf"}]}), encoding="utf-8")
            return


def synthetic_sky(studio_dir):
    # The renderer resolves these exact names but decodes images by their contents.
    content = Path(studio_dir) / "content"
    faces = content / "textures" / "sky"
    faces.mkdir(parents=True)
    face = black_png(512)
    for side in ("bk", "dn", "ft", "lf", "rt", "up"):
        (faces / f"sky512_{side}.tex").write_bytes(face)
    (content / "sky").mkdir()
    disc = black_png(64)
    for name in ("sun.jpg", "moon.jpg"):
        (content / "sky" / name).write_bytes(disc)


class PlayTestWrapperTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))

    def test_request_goes_as_json_with_local_stores_forced(self):
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.dict(playtest.os.environ, {"KIU_REAL_STORES": "1", "KIU_PLACE_ID": "5"}), \
                mock.patch.object(playtest.play_process, "run", return_value=completed({"ok": True})) as run:
            self.assertEqual(playtest.play_test({"file": "a.rbxl", "seconds": 5, "probe": None}), {"ok": True})
        self.assertEqual(json.loads(run.call_args.kwargs["input"]), {"file": "a.rbxl", "seconds": 5})
        environment = run.call_args.kwargs["env"]
        self.assertEqual(environment["KIU_LOCAL_STORES"], "1")
        self.assertNotIn("KIU_REAL_STORES", environment)
        self.assertNotIn("KIU_PLACE_ID", environment)
        self.assertEqual(run.call_args.kwargs["timeout"], 5 + 60 + 120, "the game seconds, the real time to start, a margin")

    def test_errors_and_limits(self):
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest.play_process, "run", return_value=completed({"error": "no place file x"}, 1)):
            with self.assertRaisesRegex(ValueError, "no place file"):
                playtest.play_test({"file": "x"})
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest.play_process, "run", return_value=SimpleNamespace(returncode=101, stdout="", stderr="panic")):
            with self.assertRaisesRegex(RuntimeError, "exit 101") as failed:
                playtest.play_test({"file": "x"})
            self.assertNotIn("panic", str(failed.exception))
        with self.assertRaises(ValueError):
            playtest.play_test({"file": "x", "seconds": 9999})
        with self.assertRaises(ValueError):
            playtest.play_test({})

    def test_binary_lookup_and_profile_folders(self):
        binary = self.root.resolve() / "Versão local" / ("play_test.exe" if os.name == "nt" else "play_test")
        with mock.patch.dict(playtest.os.environ, {"STUDIOWORKFLOW_PLAY_TEST": str(binary)}, clear=True), \
                mock.patch("studioworkflow.prebuilt.installed", side_effect=AssertionError("unexpected package lookup")):
            self.assertEqual(playtest.play_binary(), binary)
        with mock.patch.dict(playtest.os.environ, {"STUDIOWORKFLOW_PLAY_TEST": "", "CARGO_TARGET_DIR": str(self.root)}), \
                mock.patch("studioworkflow.prebuilt.installed", return_value=None), \
                mock.patch("studioworkflow.prebuilt.host_target", return_value=None), \
                mock.patch.object(playtest, "REPOSITORY", self.root), mock.patch.object(playtest, "on_path", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "cargo build --locked --release -j 1"):
                playtest.play_binary()
        self.assertEqual(playtest.profile_folder(self.root, "lobby", "alice"),
                         self.root / ".studio-workflow" / "play-profiles" / "lobby" / "alice")
        for bad in ("../x", "a/b", "", "x" * 41):
            with self.assertRaises(ValueError):
                playtest.profile_folder(self.root, "lobby", bad)


SCRIPTED_REPORT = {"ok": True, "steps": [], "stopped": "steps done"}


class ScriptedRequestTest(unittest.TestCase):
    def run_with(self, request, payload=None):
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(playtest.play_process, "run", return_value=completed(payload or SCRIPTED_REPORT)) as run:
            playtest.play_test(request)
        return run.call_args.kwargs

    def test_game_time_and_real_time_have_their_own_limits(self):
        sent = self.run_with({"file": "a.rbxl", "steps": [{"wait": "workspace.Won.Value"}], "seconds": 1800})
        self.assertEqual(json.loads(sent["input"])["seconds"], 1800)
        self.assertEqual(sent["timeout"], 45 + 180, "the real budget, not the game time")
        with self.assertRaises(ValueError):
            self.run_with({"file": "a.rbxl", "steps": [], "seconds": 3601})
        with self.assertRaises(ValueError):
            self.run_with({"file": "a.rbxl", "seconds": 301})
        sent = self.run_with({"file": "a.rbxl", "until": "workspace.Won.Value", "real_seconds": 300})
        self.assertEqual(sent["timeout"], 300 + 180)
        for bad in ({"steps": [], "real_seconds": 601}, {"speed": 2, "real_seconds": 0}):
            with self.assertRaises(ValueError):
                self.run_with({"file": "a.rbxl", **bad})
        sent = self.run_with({"file": "a.rbxl", "steps": [{"click": "Play"}], "real_seconds": 300,
                              "device": ["phone", "tablet", "pc"]})
        self.assertEqual(sent["timeout"], 3 * 300 + 180, "one run per device")

    def test_a_plain_run_is_allowed_the_real_time_its_place_takes_to_start(self):
        # The binary allows as long again in real time for startup, at least a minute.
        self.assertEqual(playtest.time_limit({"file": "a.rbxl"}), 10 + 60 + 120)
        self.assertEqual(playtest.time_limit({"file": "a.rbxl", "seconds": 0.5}), 0.5 + 60 + 120)
        self.assertEqual(playtest.time_limit({"file": "a.rbxl", "seconds": 300}), 300 + 300 + 120)

    def test_a_binary_from_before_the_scripted_fields_is_not_taken_for_a_pass(self):
        plain = {"ok": True, "played_seconds": 10, "problems": {"errors": 0}, "output": []}
        with self.assertRaisesRegex(RuntimeError, "older than this request and ignored its scripted fields; run: cargo build"):
            self.run_with({"file": "a.rbxl", "steps": [{"click": "Play"}]}, plain)
        for report in (SCRIPTED_REPORT, {"ok": True, "runs": [SCRIPTED_REPORT, SCRIPTED_REPORT]}):
            self.run_with({"file": "a.rbxl", "device": ["phone", "pc"]}, report)
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(playtest.play_process, "run", return_value=completed(plain)):
            self.assertEqual(playtest.play_test({"file": "a.rbxl", "seconds": 10}), plain, "a plain run is a plain report")

    def test_a_binary_from_before_local_scripts_is_not_taken_for_a_run_with_them(self):
        plain = {"ok": True, "played_seconds": 10, "problems": {"errors": 0}, "output": []}
        files = self.enterContext(tempfile.TemporaryDirectory())
        request = {"file": "a.rbxl", "local_scripts": files}
        with self.assertRaisesRegex(RuntimeError, "played the place without the local script files; run: cargo build"):
            self.run_with(request, plain)
        sent = self.run_with(request, {**plain, "local_scripts": {"changed": [], "same": 3}})
        snapshot = Path(json.loads(sent["input"])["local_scripts"])
        self.assertNotEqual(snapshot, Path(files))
        self.assertFalse(snapshot.exists())
        self.assertEqual(request["local_scripts"], files)

    def test_studio_fonts_folder_goes_to_the_binary(self):
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.object(playtest, "studio_folder", return_value=Path("C:/Roblox/version-1")), \
                mock.patch.dict(playtest.os.environ, {"KIUSTUDIO_STUDIO_DIR": ""}), \
                mock.patch.object(playtest.play_process, "run", return_value=completed({"ok": True})) as run:
            playtest.play_test({"file": "a.rbxl"})
            self.assertEqual(run.call_args.kwargs["env"]["KIUSTUDIO_STUDIO_DIR"], str(Path("C:/Roblox/version-1")))
            with mock.patch.dict(playtest.os.environ, {"KIUSTUDIO_STUDIO_DIR": "D:/own"}):
                playtest.play_test({"file": "a.rbxl"})
            self.assertEqual(run.call_args.kwargs["env"]["KIUSTUDIO_STUDIO_DIR"], "D:/own", "an explicit folder wins")

    def test_tool_passes_the_scripted_fields_only_when_given(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "a.rbxl").write_bytes(b"x")
        game = FakeGame(root)
        scripted = {
            "mode": "play",
            "steps": [{"click": "Reroll", "times": 10}], "watch": {"trait": "player:GetAttribute('Trait')"},
            "report": "full", "on": "client",
            "until": "workspace.Won.Value", "speed": "max", "real_seconds": 60,
            "device": ["phone", "pc"],
            "players": 2,
        }
        with mock.patch.object(playtest, "play_test", return_value={"ok": True}) as run:
            mcp.tool_play_test(game, {"file": "a.rbxl", **scripted})
            sent = run.call_args.args[0]
            self.assertEqual({key: sent[key] for key in scripted}, scripted)
            mcp.tool_play_test(game, {"file": "a.rbxl", "seconds": 3})
            self.assertFalse(set(scripted) & set(run.call_args.args[0]), "a plain run is sent as before")
        self.assertTrue(set(scripted) <= set(mcp.TOOLS["play_test"][2]), "every field is in the tool schema")
        self.assertEqual(set(playtest.SCRIPTED) | {"on"}, set(scripted), "and every scripted field is tried here")


class FakeGame:
    def __init__(self, root):
        self.root = Path(root)
        self.state = self.root / ".studio-workflow"
        self.state.mkdir(exist_ok=True)
        self.config = {"places": {"lobby": {"place_id": 1}}, "port": 1}
        self.calls = []

    place = mcp.Game.place

    def live(self, place, operation, **fields):
        self.calls.append((place, operation, fields))
        if operation == "export":
            Path(fields["path"]).write_bytes(b"rbxl")
        return {"ok": True}


class LiveLuauAndPlayToolTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.game = FakeGame(self.root)

    def test_live_luau_needs_confirm_unless_read_only(self):
        with self.assertRaisesRegex(mcp.ToolError, "confirm"):
            mcp.tool_live_luau(self.game, {"code": "workspace.Part:Destroy()"})
        with self.assertRaises(mcp.ToolError):
            mcp.tool_live_luau(self.game, {"code": "  ", "confirm": True})
        mcp.tool_live_luau(self.game, {"code": "return 1", "read_only": True})
        self.assertEqual(self.game.calls[-1], ("lobby", "run", {"code": "return 1", "read_only": True, "timeout": None}))
        mcp.tool_live_luau(self.game, {"code": "x()", "confirm": True, "timeout": 3})
        self.assertEqual(self.game.calls[-1][2]["read_only"], False)
        self.assertIn("live_luau", mcp.TOOLS)

    def test_play_test_exports_the_live_place_and_cleans_up(self):
        with mock.patch.object(playtest, "play_test", return_value={"ok": True}) as run:
            self.assertEqual(mcp.tool_play_test(self.game, {"seconds": 3, "profile": "alice", "user": "-2"}), {"ok": True})
        place, operation, fields = self.game.calls[-1]
        self.assertEqual((place, operation), ("lobby", "export"))
        request = run.call_args.args[0]
        self.assertEqual(request["file"], str(Path(fields["path"]).with_name("lobby-last.rbxl")))
        self.assertFalse(Path(fields["path"]).exists(), "the export took the name that a warm process knows")
        self.assertEqual(request["profile_dir"], str(self.root / ".studio-workflow" / "play-profiles" / "lobby" / "alice"))
        self.assertEqual((request["reset_profile"], request["allow_http"], request["user"]), (False, False, "-2"))

    def test_play_test_of_a_file_and_argument_errors(self):
        (self.root / "maps").mkdir()
        (self.root / "maps" / "City Map.rbxl").write_bytes(b"x")
        with mock.patch.object(playtest, "play_test", return_value={"ok": True}) as run:
            mcp.tool_play_test(self.game, {"file": "maps/City Map.rbxl", "profile": "p1", "reset_profile": True})
        request = run.call_args.args[0]
        self.assertEqual(request["file"], str(self.root / "maps" / "City Map.rbxl"))
        self.assertIn(str(Path("play-profiles") / "file-city-map" / "p1"), request["profile_dir"])
        self.assertTrue(request["reset_profile"])
        self.assertEqual(self.game.calls, [], "a file run needs no observer")
        with self.assertRaisesRegex(mcp.ToolError, "No place file"):
            mcp.tool_play_test(self.game, {"file": "missing.rbxl"})
        with self.assertRaisesRegex(mcp.ToolError, "needs profile"):
            mcp.tool_play_test(self.game, {"file": "maps/City Map.rbxl", "reset_profile": True})
        with self.assertRaisesRegex(mcp.ToolError, "profile name"):
            mcp.tool_play_test(self.game, {"file": "maps/City Map.rbxl", "profile": "../up"})


class Held:
    """Fake play_test that runs until released or cancelled."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.stopped = threading.Event()

    def __call__(self, request, job=None):
        self.started.set()
        while not self.release.wait(0.01):
            if job is not None and job.cancelled:
                self.stopped.set()
                raise playtest.Cancelled("play_test was cancelled")
        return {"ok": True}


def not_live(place, operation, **fields):
    raise mcp.NotLive("no observer runs")


class BackgroundPlayToolTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.game = FakeGame(self.root)
        self.folder = self.root / ".studio-workflow" / "play"
        (self.root / "p.rbxl").write_bytes(b"x")
        self.enterContext(mock.patch.dict(mcp.PLAYS, clear=True))
        self.enterContext(mock.patch.object(mcp, "PLAY_TOPICS", set()))
        self.addCleanup(mcp.cancel_plays)

    def test_visual_calls_are_private_and_keep_reports_on_disk(self):
        args = {"file": "p.rbxl", "steps": [{"capture": {"focus": "Workspace.Sign"}}]}
        reply = {**SCRIPTED_REPORT, "visual": {"frames": 1}, "output": ["details"]}
        studio_dir = disposable_studio(self.root)
        with mock.patch.object(playtest, "play_binary", return_value=Path("play_test")), \
                mock.patch.dict(os.environ, {"KIUSTUDIO_WEB_PROFILE_ID": "secret", "KIUSTUDIO_STUDIO_DIR": studio_dir}), \
                mock.patch.object(playtest.Job, "run", return_value=(0, json.dumps(reply), "")) as run:
            first = mcp.tool_play_test(self.game, args)
            second = mcp.tool_play_test(self.game, {**args, "report": "full"})
        self.assertNotEqual(first["log"], second["log"])
        self.assertNotIn("output", first)
        self.assertEqual(json.loads(Path(first["log"]).read_text())["output"], second["output"])
        _, text, _, env = run.call_args.args
        self.assertNotIn("KIUSTUDIO_WEB_PROFILE_ID", env)
        self.assertEqual(env["KIUSTUDIO_STUDIO_DIR"], studio_dir)
        self.assertFalse(Path(env["TMP"]).exists())
        self.assertEqual(Path(json.loads(text)["capture_dir"]), Path(second["log"]).parent)
        self.assertFalse(self.game.calls)

    def test_visual_rejects_live_and_online_options_before_access(self):
        for fields in ({}, {"file": "p.rbxl", "profile": "my-save"}, {"source": "saved", "allow_http": True}):
            with self.assertRaises(mcp.ToolError):
                mcp.tool_play_test(self.game, {"steps": [{"capture": True}], **fields})
        self.assertFalse(self.game.calls)

    def test_concurrent_visual_saved_reads_keep_existing_versions(self):
        self.game.cli = lambda *args: {"latest_version": 92}
        self.folder.mkdir()
        previous = self.folder / "lobby-saved-v91.rbxl"
        previous.write_bytes(b"keep")
        barrier = threading.Barrier(2)

        def download(*args):
            barrier.wait(timeout=5)
            return b"<roblox!sample"

        with mock.patch.object(studio, "download_place", download), \
                mock.patch.object(packages, "read_key", return_value="test"), \
                mock.patch.object(playtest, "play_test", side_effect=lambda r, job: {"ok": Path(r["file"]).read_bytes() == b"<roblox!sample"}):
            args = {"source": "saved", "wait": 0, "steps": [{"capture": True}]}
            calls = [mcp.tool_play_test(self.game, args) for _ in range(2)]
            for call in calls:
                result = mcp.tool_play_test(self.game, {"run_id": call["run_id"]}) if call.get("running") else call
                self.assertTrue(result["ok"])
        self.assertEqual(previous.read_bytes(), b"keep")

    def test_a_run_that_outlasts_the_wait_answers_run_id_and_reports_later(self):
        held = Held()
        with mock.patch.object(playtest, "play_test", held):
            started = mcp.tool_play_test(self.game, {"seconds": 3, "wait": 0})
            self.assertEqual((started["running"], list(mcp.PLAYS)), (True, [started["run_id"]]))
            self.assertIn(f'run_id="{started["run_id"]}"', started["note"])
            self.assertEqual(len(list(self.folder.iterdir())), 1, "the place is there while the run plays it")
            self.assertTrue(mcp.tool_play_test(self.game, {"run_id": started["run_id"], "wait": 0.05})["running"])
            held.release.set()
            self.assertEqual(mcp.tool_play_test(self.game, {"run_id": "last", "wait": 20}), {"ok": True})
        self.assertEqual([path.name for path in self.folder.iterdir()], ["lobby-last.rbxl"],
                         "the export is kept under one name, not left behind once per run")
        self.assertEqual(mcp.PLAYS, {})
        with self.assertRaisesRegex(mcp.ToolError, "No play test " + started["run_id"]):
            mcp.tool_play_test(self.game, {"run_id": started["run_id"]})

    def test_cancel_ends_the_run_and_needs_its_id(self):
        held = Held()
        with mock.patch.object(playtest, "play_test", held):
            started = mcp.tool_play_test(self.game, {"file": "p.rbxl", "wait": 0})
            self.assertTrue(held.started.wait(30))
            result = mcp.tool_play_test(self.game, {"run_id": started["run_id"], "cancel": True})
        self.assertEqual((result["cancelled"], result["run_id"]), (True, started["run_id"]))
        self.assertTrue(held.stopped.is_set())
        self.assertEqual(mcp.PLAYS, {})
        with self.assertRaisesRegex(mcp.ToolError, "cancel needs run_id"):
            mcp.tool_play_test(self.game, {"cancel": True})
        with self.assertRaisesRegex(mcp.ToolError, "wait must be between 0 and 600"):
            mcp.tool_play_test(self.game, {"file": "p.rbxl", "wait": 601})

    def test_shared_profile_jobs_reach_the_project_limit_and_cancel_independently(self):
        limit = mcp.MAX_PROJECT_PLAYS
        self.assertGreaterEqual(limit, 3)
        ready = threading.Barrier(limit + 1, timeout=10)

        def hold(command, *, job, **kwargs):
            ready.wait()
            job._io_ready.wait(10)
            job.raise_if_cancelled()
            raise AssertionError("Expected cancellation")

        with mock.patch.dict(os.environ, {"HOME": str(self.root), "USERPROFILE": str(self.root)}, clear=True), \
                mock.patch.object(playtest, "play_binary", return_value=self.root / "play_test"), \
                mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(playtest.play_process, "run", side_effect=hold) as run:
            args = {"file": "p.rbxl", "user": "-2", "wait": 0}
            try:
                for i in range(limit):
                    request = dict(args, profile="alice") if i < 2 else args
                    self.assertTrue(mcp.tool_play_test(self.game, request)["running"])
                ready.wait()
                shared = str(playtest.profile_folder(self.root, "file-p", "alice"))
                profiles = [json.loads(call.kwargs["input"]).get("profile_dir") for call in run.call_args_list]
                self.assertCountEqual(profiles, [shared, shared] + [None] * (limit - 2))
                with self.assertRaisesRegex(mcp.ToolError, "Too many pending play tests"):
                    mcp.tool_play_test(self.game, args)
                for run_id, job in list(mcp.PLAYS.items()):
                    self.assertFalse(job.done.is_set())
                    reply = mcp.tool_play_test(self.game, {"run_id": run_id, "cancel": True})
                    self.assertTrue(reply["cancelled"])
                    self.assertIsInstance(job.error, playtest.Cancelled)
                self.assertEqual(run.call_count, limit)
                self.assertFalse(mcp.PLAYS)
            finally:
                ready.abort()
                mcp.cancel_plays()

    def test_a_call_the_client_gave_up_on_ends_its_run(self):
        held, calls = Held(), mcp.Calls()
        with mock.patch.object(mcp, "CALLS", calls), mock.patch.object(playtest, "play_test", held):
            self.assertTrue(calls.begin(7))
            timer = threading.Timer(0.2, calls.cancel, (7,))
            timer.start()
            self.addCleanup(timer.cancel)
            began = time.monotonic()
            try:
                mcp.tool_play_test(self.game, {"file": "p.rbxl", "wait": 60})
            except mcp.ToolError as error:
                self.assertIn("cancelled", str(error))
            self.assertLess(time.monotonic() - began, 20, "the call did not sit out its wait")
            self.assertTrue(held.stopped.wait(10), "nobody has the run_id: the run is ended, not left playing")
            self.assertFalse(calls.end(), "and no answer is written")

    def test_cancel_kills_the_binary(self):
        waiting, killed = threading.Event(), threading.Event()
        process = mock.Mock(stdin=io.BytesIO(), stdout=io.BytesIO(), stderr=io.BytesIO(), returncode=None)
        process.poll.side_effect = lambda: process.returncode

        def wait(timeout):
            waiting.set()
            if not killed.wait(min(timeout, 5)):
                raise subprocess.TimeoutExpired("play_test", timeout)
            return process.returncode

        def kill():
            process.returncode = -9
            killed.set()

        process.wait.side_effect = wait
        process.kill.side_effect = kill
        def run(request, job):
            return job.run(["play_test"], json.dumps(request), 300, {})

        with mock.patch.object(playtest, "play_test", run), \
                mock.patch.object(playtest.play_process, "os", SimpleNamespace(name="nt")), \
                mock.patch.object(studio, "_cancel_windows_io"), \
                mock.patch.object(subprocess, "Popen", return_value=process) as spawn:
            job = playtest.Job({"file": "p.rbxl"})
            self.assertTrue(waiting.wait(30))
            self.assertIs(job.process, process)
            self.assertIsNone(process.poll(), "the binary runs")
            job.cancel()
            self.assertTrue(job.wait(30))
            late = playtest.Job({"file": "p.rbxl"}, prepare=lambda job: job.cancel())
            self.assertTrue(late.wait(30))
            spawn.assert_called_once()
        process.kill.assert_called_once_with()
        self.assertIsNotNone(process.poll(), "the binary was ended, not left running")
        self.assertIsInstance(job.error, playtest.Cancelled)
        self.assertIsNone(late.process, "a run cancelled before it started never starts the binary")

    def test_a_failed_run_is_a_tool_error_and_a_bad_request_never_starts(self):
        with mock.patch.object(playtest, "play_test", side_effect=RuntimeError("play_test failed: boom")):
            with self.assertRaisesRegex(mcp.ToolError, "play_test failed: boom"):
                mcp.tool_play_test(self.game, {"seconds": 3})
        self.assertEqual(mcp.PLAYS, {})
        with mock.patch.object(playtest, "play_test") as run:
            with self.assertRaisesRegex(mcp.ToolError, "seconds must be between"):
                mcp.tool_play_test(self.game, {"seconds": 100000})
        run.assert_not_called()
        self.assertEqual([path.name for path in self.folder.iterdir()], ["lobby-last.rbxl"],
                         "the place exported for the refused run is removed")

    def test_without_an_observer_the_error_names_the_ways_to_play_anyway(self):
        self.game.live = not_live
        with self.assertRaises(mcp.ToolError) as refused:
            mcp.tool_play_test(self.game, {"seconds": 3})
        message = str(refused.exception)
        self.assertIn("no observer runs", message)
        self.assertIn('source="saved"', message)
        self.assertNotIn('source="last"', message)
        self.assertNotIn("take_over", message)
        self.assertEqual(list(self.folder.iterdir()), [])
        with self.assertRaisesRegex(mcp.ToolError, "No earlier export"):
            mcp.tool_play_test(self.game, {"source": "last"})
        with self.assertRaisesRegex(mcp.ToolError, "file or source, not both"):
            mcp.tool_play_test(self.game, {"file": "p.rbxl", "source": "saved"})
        with self.assertRaisesRegex(mcp.ToolError, "source must be live, saved or last"):
            mcp.tool_play_test(self.game, {"source": "cloud"})

    def test_source_last_plays_the_place_of_the_last_live_run(self):
        last = self.folder / "lobby-last.rbxl"
        with mock.patch.object(playtest, "play_test", side_effect=lambda request, job=None: {"ok": True}) as run:
            self.assertEqual(mcp.tool_play_test(self.game, {"seconds": 3}), {"ok": True})
            self.game.live = not_live  # Studio took the place over from the observer
            result = mcp.tool_play_test(self.game, {"seconds": 3, "source": "last"})
        self.assertEqual(run.call_args.args[0]["file"], str(last))
        self.assertEqual(result["place_source"]["from"], "last")
        self.assertLess(result["place_source"]["exported_seconds_ago"], 60)
        self.assertTrue(last.is_file(), "kept for the next run")
        with self.assertRaisesRegex(mcp.ToolError, 'source="last" the copy a play_test last exported'):
            mcp.tool_play_test(self.game, {"seconds": 3})

    def test_source_saved_downloads_the_version_saved_to_roblox_once(self):
        downloads, status = [], {"place": "lobby", "latest_version": 41, "saved_seconds_ago": 90,
                                 "last_script_edit_seconds_ago": 10, "safe_to_close": False}
        asked = []

        def cli(*arguments):
            asked.append(arguments)
            return dict(status)

        def download(key, place_id, version):
            downloads.append((key, place_id, version))
            return b"<roblox!binary" if version == 41 else b"<roblox version=\"4\"></roblox>"

        self.game.cli, self.game.live = cli, not_live
        with mock.patch.object(studio, "download_place", download), \
                mock.patch.object(packages, "read_key", return_value="the-key"), \
                mock.patch.object(playtest, "play_test", side_effect=lambda request, job=None: {"played": request["file"]}):
            first = mcp.tool_play_test(self.game, {"seconds": 3, "source": "saved"})
            second = mcp.tool_play_test(self.game, {"seconds": 3, "source": "saved"})
            status.update(latest_version=42, safe_to_close=True)
            third = mcp.tool_play_test(self.game, {"seconds": 3, "source": "saved"})
        self.assertEqual(asked[0], ("studio-saved", "--place", "lobby"))
        self.assertEqual(downloads, [("the-key", 1, 41), ("the-key", 1, 42)], "a version is downloaded once")
        self.assertEqual(first["played"], str(self.folder / "lobby-saved-v41.rbxl"))
        self.assertEqual(second["played"], first["played"])
        self.assertEqual(first["place_source"]["from"], "saved")
        self.assertEqual((first["place_source"]["version"], first["place_source"]["saved_seconds_ago"]), (41, 90))
        self.assertIn("10 s ago are newer than this saved version", first["place_source"]["caution"])
        self.assertEqual(third["played"], str(self.folder / "lobby-saved-v42.rbxlx"), "an XML place keeps its own suffix")
        self.assertNotIn("caution", third["place_source"])
        self.assertEqual(sorted(path.name for path in self.folder.iterdir()),
                         ["lobby-saved-v42.rbxlx", "lobby-saved.json"], "the older version does not pile up")
        self.assertEqual(json.loads((self.folder / "lobby-saved.json").read_text(encoding="utf-8"))["version"], 42)

    def test_local_scripts_sends_the_folder_of_the_place_files(self):
        status = {"place": "lobby", "latest_version": 41, "saved_seconds_ago": 90,
                  "last_script_edit_seconds_ago": 10, "safe_to_close": False}
        self.game.cli, self.game.live = (lambda *arguments: dict(status)), not_live
        (self.folder).mkdir(parents=True)
        (self.folder / "lobby-saved-v41.rbxl").write_bytes(b"<roblox!binary")
        sent = []

        def play(request, job=None):
            sent.append(request)
            return {"ok": True, "local_scripts": {"changed": ["ServerScriptService/Main.server.luau"], "same": 2}}

        with mock.patch.object(packages, "read_key", return_value="the-key"), \
                mock.patch.object(playtest, "play_test", side_effect=play):
            with self.assertRaisesRegex(mcp.ToolError, "No script files of lobby in this workspace"):
                mcp.tool_play_test(self.game, {"source": "saved", "local_scripts": True})
            files = self.root / "studio" / "lobby" / "Files"
            files.mkdir(parents=True)
            with self.assertRaisesRegex(mcp.ToolError, "local_scripts needs place"):
                mcp.tool_play_test(self.game, {"file": "p.rbxl", "local_scripts": True})
            over_saved = mcp.tool_play_test(self.game, {"source": "saved", "local_scripts": True})
            over_file = mcp.tool_play_test(self.game, {"file": "p.rbxl", "place": "lobby", "local_scripts": True})
            saved_only = mcp.tool_play_test(self.game, {"source": "saved"})
        self.assertEqual([request.get("local_scripts") for request in sent], [str(files), str(files), None])
        self.assertEqual(over_saved["local_scripts"]["changed"], ["ServerScriptService/Main.server.luau"])
        self.assertNotIn("caution", over_saved["place_source"], "the files hold the edits the saved version is missing")
        self.assertNotIn("place_source", over_file)
        self.assertIn("newer than this saved version", saved_only["place_source"]["caution"])
        self.assertIn("local_scripts=true plays the local script files over it", saved_only["place_source"]["caution"])
        self.assertIn("local_scripts", mcp.TOOLS["play_test"][2])

    def test_source_saved_says_what_went_wrong(self):
        self.game.cli = mock.Mock(side_effect=ValueError("Set package_api_key_file with init --package-key-file PATH"))
        with self.assertRaisesRegex(mcp.ToolError, "Could not read the saved versions of the place: Set package_api_key"):
            mcp.tool_play_test(self.game, {"source": "saved"})
        self.game.cli = mock.Mock(return_value={"latest_version": 7, "saved_seconds_ago": 5, "safe_to_close": True})
        with mock.patch.object(studio, "download_place", side_effect=RuntimeError("403 Forbidden")), \
                mock.patch.object(packages, "read_key", return_value="the-key"), \
                mock.patch.object(playtest, "play_test") as run:
            with self.assertRaisesRegex(mcp.ToolError, r"Could not download the saved place \(v7\): 403 Forbidden"):
                mcp.tool_play_test(self.game, {"source": "saved"})
        run.assert_not_called()
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_what_a_headless_run_never_shows_is_listed_once_per_session(self):
        notes = ["visuals, sounds, animations: not rendered", "assets: 3 could not be loaded",
                 "layout: sizes follow the engine's own fonts"]
        with mock.patch.object(playtest, "play_test",
                               side_effect=lambda request, job=None: {"ok": True, "not_covered": list(notes)}):
            first = mcp.tool_play_test(self.game, {"file": "p.rbxl"})
            second = mcp.tool_play_test(self.game, {"file": "p.rbxl"})
            full = mcp.tool_play_test(self.game, {"file": "p.rbxl", "report": "full"})
        self.assertEqual(first["not_covered"], notes)
        self.assertEqual((second["not_covered"], second["omitted"]), (["assets: 3 could not be loaded"], ["not_covered"]))
        self.assertEqual(mcp.tool_play_test(self.game, {"run_id": second["run_id"], "report": "full"})["not_covered"], notes)
        self.assertEqual(full["not_covered"], notes)


class _NativePlay(unittest.TestCase):
    def setUp(self):
        self.binary = native_play_binary()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        environment = {k: v for k, v in os.environ.items()
                       if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
        environment.update(dict.fromkeys(("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                                          "TEMP", "TMP", "TMPDIR"), str(self.root)))
        environment["KIUSTUDIO_STUDIO_DIR"] = disposable_studio(self.root)
        environment.update(CARGO_BUILD_JOBS="1", RAYON_NUM_THREADS="1", RUST_TEST_THREADS="1")
        self.environment = environment
        self.enterContext(mock.patch.dict(os.environ, environment, clear=True))

    def assert_saved_player(self, profile, user):
        # Missing or unreadable identity would let an implicit replay consult Studio.
        saved = json.loads((profile / "identity.json").read_text(encoding="utf-8"))
        self.assertIs(type(saved["user_id"]), int)
        self.assertEqual(saved, {"name": f"Player{-user}", "user_id": user})


class NativePlayEnvironmentTest(_NativePlay):
    def setUp(self):
        inherited = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.selected = inherited / "play_test"
        self.enterContext(mock.patch.dict(os.environ, {"KIUSTUDIO_STUDIO_DIR": str(inherited)}))
        self.discover = self.enterContext(mock.patch.object(playtest, "studio_folder", return_value=None))
        with mock.patch(__name__ + ".native_play_binary", return_value=self.selected):
            super().setUp()

    def test_host_and_children_use_only_the_fixture_studio_directory(self):
        directory = Path(os.environ["KIUSTUDIO_STUDIO_DIR"])
        self.assertTrue(directory.is_absolute())
        self.assertEqual(directory.parent, self.root)
        self.assertTrue(directory.is_dir())
        self.assertEqual(self.environment["KIUSTUDIO_STUDIO_DIR"], str(directory))
        with mock.patch.object(playtest.play_process, "run", return_value=completed({"ok": True})) as run:
            playtest.play_test({"_binary": self.binary, "file": str(self.root / "place.rbxlx")})
        self.discover.assert_not_called()
        self.assertEqual(run.call_args.args[0], [str(self.selected)])
        self.assertEqual(run.call_args.kwargs["env"]["KIUSTUDIO_STUDIO_DIR"], str(directory))


class RealPlayTest(_NativePlay):
    """Needs the built binary. The place is generated locally, no network."""

    def setUp(self):
        super().setUp()
        self.place = self.root / "place.rbxlx"
        self.place.write_text(PLACE, encoding="utf-8")
        self.profile = self.root / "profiles" / "alice"

    def play(self, **fields):
        return playtest.play_test({"file": str(self.place), "seconds": 8, **fields, "_binary": self.binary})

    def test_reports_errors_output_and_local_stores_only(self):
        result = self.play(probe=PROBE, user=-3)
        self.assertEqual(result["probe"], {"finished": True, "value": 1})
        self.assertEqual(result["player"], {"name": "Player3", "user_id": -3, "from": "user"})
        problems = {group["message"]: group for group in result["problems"]["groups"]}
        failure = problems["ServerScriptService.Main:12: deliberate failure"]
        self.assertEqual((failure["level"], failure["script"], failure["line"]), ("error", "ServerScriptService.Main", 12))
        self.assertIn("a warning", problems)
        self.assertTrue(any("using local DataStores" in message for message in problems), problems)
        self.assertEqual(result["datastores"], {"mode": "memory"})
        self.assertEqual(result["http"], "off")
        texts = [line["text"] for line in result["output"]]
        self.assertIn("server started", texts)
        self.assertTrue(any(t.startswith("http false") for t in texts), texts)
        self.assertNotIn("profile", result)

    def test_local_script_files_play_over_the_scripts_of_the_place(self):
        files = self.root / "Files"
        (files / "ServerScriptService").mkdir(parents=True)
        (files / "ReplicatedStorage").mkdir()
        (files / "ServerScriptService" / "Main.legacy.luau").write_text(
            'print("edited locally", require(game.ReplicatedStorage.Fresh))', encoding="utf-8", newline="")
        (files / "ReplicatedStorage" / "Fresh.luau").write_text('return "from a new module"', encoding="utf-8", newline="")
        place = PLACE.replace(
            '<Item class="Players"',
            '<Item class="ReplicatedStorage" referent="R"><Properties><string name="Name">ReplicatedStorage</string>'
            '</Properties></Item>\n  <Item class="Players"')
        self.place.write_text(place, encoding="utf-8")
        result = self.play(seconds=2, local_scripts=str(files))
        self.assertEqual(result["local_scripts"], {"changed": ["ServerScriptService/Main.legacy.luau"],
                                                   "created": ["ReplicatedStorage/Fresh.luau"], "same": 0})
        texts = [line["text"] for line in result["output"]]
        self.assertIn("edited locally from a new module", texts)
        self.assertNotIn("server started", texts, "the script of the place file did not run")
        self.assertIn("server started", self.place.read_text(encoding="utf-8"), "and the place file is as it was")
        with self.assertRaisesRegex(ValueError, "local_scripts is the folder of the place's script files"):
            self.play(local_scripts=str(self.root / "nowhere"))

    def test_binary_forces_local_stores_even_when_asked_for_real_ones(self):
        request = {"file": str(self.place), "seconds": 6, "probe": PROBE, "profile_dir": str(self.profile), "user": -2}
        environment = {**self.environment, "KIU_REAL_STORES": "1", "KIU_PLACE_ID": "123", "KIU_UNIVERSE_ID": "456"}
        done = subprocess.run([str(self.binary)], input=json.dumps(request), capture_output=True, text=True, encoding="utf-8",
                              cwd=self.root, env=environment, timeout=120, creationflags=playtest.NO_WINDOW)
        self.assertEqual(done.returncode, 0)
        result = json.loads(done.stdout)
        self.assertEqual(result["player"], {"name": "Player2", "user_id": -2, "from": "user"})
        self.assertEqual((result["datastores"]["mode"], result["http"]), ("local", "off"))
        self.assertEqual(result["probe"]["value"], 1, result)
        self.assertTrue(any("using local DataStores" in g["message"] for g in result["problems"]["groups"]))
        saved = list((self.profile / "data" / "datastores").rglob("store.json"))
        self.assertEqual(len(saved), 1, "the save is a local file in the profile")

    def test_a_job_gives_the_same_report_and_a_cancelled_one_ends_the_binary(self):
        job = playtest.Job({"_binary": self.binary, "file": str(self.place), "seconds": 8, "probe": PROBE, "user": -3})
        if not job.wait(120):
            job.cancel()
            self.assertTrue(job.wait(30), "the timed-out job did not stop")
            self.fail("the first job timed out")
        self.assertIsNone(job.error)
        self.assertIsNotNone(job.process.poll())
        self.assertEqual(job.result["probe"], {"finished": True, "value": 1})
        long = playtest.Job({"_binary": self.binary, "file": str(self.place), "seconds": 120,
                             "profile_dir": str(self.profile), "user": -3})
        try:
            deadline = time.monotonic() + 30
            # The writer creates identity.json only after acquiring the profile lock.
            while not (self.profile / "identity.json").is_file() and time.monotonic() < deadline:
                if long.wait(0.02):
                    break
            self.assertIsNotNone(long.process, "the binary started")
            self.assertTrue((self.profile / "identity.json").is_file(), "the writer opened its profile")
            with (self.profile / ".lock").open("r+b") as lock:
                with self.assertRaises(BlockingIOError):
                    lock_file(lock, blocking=False)
        finally:
            long.cancel()
            self.assertTrue(long.wait(30), "a cancelled run ends long before its two minutes")
        self.assertIsInstance(long.error, playtest.Cancelled)
        self.assertIsNotNone(long.process.poll())
        with (self.profile / ".lock").open("r+b") as lock:
            lock_file(lock, blocking=False)

    def test_seeded_save_is_what_the_game_loads(self):
        # A copied "real" save of 41 visits that the game's UpdateAsync continues from.
        seed = [{"store": "Counter", "key": "player_-2", "value": 41, "user_ids": [5], "metadata": {"a": 1}}]
        result = self.play(probe=PROBE, profile_dir=str(self.profile), user=-2, seed=seed)
        self.assertEqual(result["probe"]["value"], 42, result.get("problems"))
        self.assertEqual(result["seeded"], [{"store": "Counter", "scope": "global", "key": "player_-2"}])

    def test_profile_persists_between_runs_and_can_be_reset(self):
        first = self.play(probe=PROBE, profile_dir=str(self.profile), user=-2)
        self.assertEqual(first["probe"]["value"], 1)
        self.assertEqual(first["profile"]["mode"], "write")
        self.assertEqual(Path(first["profile"]["folder"]), self.profile)
        second = self.play(probe=PROBE, profile_dir=str(self.profile), user=-2)
        self.assertEqual(second["probe"]["value"], 2)
        self.assert_saved_player(self.profile, -2)
        remembered = self.play(probe=PROBE, profile_dir=str(self.profile))
        self.assertEqual((remembered["player"]["user_id"], remembered["player"]["from"]), (-2, "profile"))
        self.assertEqual(remembered["probe"]["value"], 3, "without user the profile's own player plays")
        with self.assertRaisesRegex(ValueError, "belongs to Player2"):
            self.play(probe=PROBE, profile_dir=str(self.profile), user=-4)
        other = self.play(probe=PROBE, profile_dir=str(self.root / "profiles" / "bob"), user=-4)
        self.assertEqual(other["probe"]["value"], 1, "another player gets their own profile")
        reset = self.play(probe=PROBE, profile_dir=str(self.profile), user=-4, reset_profile=True)
        self.assertEqual(reset["probe"]["value"], 1)
        self.assertTrue(reset["profile"]["reset"])
        self.assert_saved_player(self.profile, -4)
        self.assertEqual(self.play(profile_dir=str(self.profile))["player"]["user_id"], -4, "reset frees the profile")

    def test_parallel_runs_are_isolated_and_one_writes_a_shared_profile(self):
        first = self.play(probe=PROBE, profile_dir=str(self.profile), user=-2)
        self.assertEqual(first["probe"]["value"], 1)
        # Hold the writer's OS lock without starting a second engine.
        with (self.profile / ".lock").open("r+b") as lock:
            lock_file(lock, blocking=False)
            snapshot = self.play(seconds=4, user=-2, profile_dir=str(self.profile))
            fresh = self.play(seconds=4, user=-2)
        writer = self.play(seconds=4, user=-2, profile_dir=str(self.profile))
        self.assertEqual([r["profile"]["mode"] for r in (snapshot, writer)], ["snapshot", "write"])
        for result in (snapshot, writer):
            self.assertIn("visits Player2 -2 2", [line["text"] for line in result["output"]])
        self.assertNotIn("profile", fresh)
        self.assertIn("visits Player2 -2 1", [line["text"] for line in fresh["output"]], "no profile: fresh data")
        after = self.play(probe=PROBE, profile_dir=str(self.profile), user=-2)
        self.assertEqual(after["probe"]["value"], 3, "only the writing run's save was kept")


class RealScriptedPlayTest(_NativePlay):
    """Needs the built binary. The game is generated locally, no network."""

    def setUp(self):
        super().setUp()
        self.place = self.root / "game.rbxlx"
        self.place.write_text(SCRIPTED_PLACE, encoding="utf-8")
        default_content(self.environment["KIUSTUDIO_STUDIO_DIR"])  # A missing file is reported as a failed asset.

    def play(self, **fields):
        return playtest.play_test({"file": str(self.place), **fields, "_binary": self.binary})

    def test_one_call_clicks_ten_times_and_says_what_changed(self):
        result = self.play(steps=[{"click": "Reroll", "times": 10}], watch={"trait": "player:GetAttribute('Trait')"})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"], [{"i": 1, "click": "Reroll", "ok": True, "times": 10,
                                           "target": "Hud.RerollButton", "changed": {"trait": 10}}])
        self.assertEqual((result["watch"]["trait"]["from"], result["watch"]["trait"]["changes"]), ("None", 10))
        self.assertIn("10 changes", result["summary"])
        self.assertTrue(result["not_covered"])
        for verbose in ("output", "problems", "file", "datastores"):
            self.assertNotIn(verbose, result, "a short report leaves the details out")
        self.assertLess(len(json.dumps(result)), 1500)

    def test_a_failed_step_says_why_and_names_what_is_close(self):
        result = self.play(steps=[{"click": "Upgrade", "timeout": 1}, {"click": "Reroll"}])
        self.assertFalse(result["ok"])
        step = result["steps"][0]
        self.assertIn("no GUI object matches", step["why"])
        self.assertIn("Reroll [Hud.RerollButton]", step["similar"])
        self.assertEqual((len(result["steps"]), result["steps_skipped"]), (1, 1), "the run stops at the failure")
        with self.assertRaisesRegex(ValueError, 'step 1: "clik" is not a step field \\(did you mean "click"\\?\\)'):
            self.play(steps=[{"clik": "Reroll"}])
        with self.assertRaisesRegex(ValueError, "watch.rolls does not compile"):
            self.play(steps=[{"click": "Reroll"}], watch={"rolls": "player.Rolls >="})

    def test_the_full_report_has_the_output_and_where_the_run_played(self):
        result = self.play(steps=[{"click": "Reroll"}, {"run": "print('rolled') return player:GetAttribute('Rolls')"}],
                           report="full")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["steps"][1]["value"], 1)
        self.assertIn("rolled", [line["text"] for line in result["output"]])
        self.assertEqual((result["datastores"], result["http"]), ({"mode": "memory"}, "off"))
        self.assertEqual(result["player"]["name"], "Player1")

    def test_scripted_saves_stay_local_in_the_profile(self):
        profile = self.root / "profiles" / "alice"
        first = self.play(steps=[{"click": "Reroll", "times": 2}], profile_dir=str(profile), user=-2,
                          watch={"rolls": "player:GetAttribute('Rolls')"})
        self.assertEqual(first["watch"]["rolls"]["to"], 2)
        self.assert_saved_player(profile, -2)
        again = self.play(steps=[{"click": "Reroll"}], profile_dir=str(profile), watch={"rolls": "player:GetAttribute('Rolls')"})
        self.assertEqual((again["watch"]["rolls"]["from"], again["watch"]["rolls"]["to"]), (2, 3))
        self.assertEqual(len(list((profile / "data" / "datastores").rglob("store.json"))), 1)

    def test_a_long_wait_runs_in_accelerated_time(self):
        result = self.play(until="workspace:GetAttribute('Wave') >= 3", seconds=600,
                           watch={"wave": "workspace:GetAttribute('Wave')"})
        self.assertTrue(result["ok"], result)
        self.assertGreaterEqual(result["time"]["played"], 90)
        self.assertLess(result["time"]["real"], 60, "90 s of game time in far less real time")
        self.assertEqual(result["watch"]["wave"]["to"], 3)
        capped = self.play(until="workspace:GetAttribute('Wave') >= 3", seconds=40)
        self.assertFalse(capped["ok"])
        self.assertIn("until was not true in 40 s", capped["stopped"])
        with self.assertRaisesRegex(ValueError, "until does not compile"):
            self.play(until="workspace.Wave >=")

    def test_each_device_is_a_run_with_its_own_layout_check(self):
        result = self.play(device=["phone", "pc"], steps=[{"click": "Reroll"}])
        phone, desktop = result["runs"]
        self.assertTrue(phone["ok"] and desktop["ok"], result)
        self.assertIn("750x390 touch", phone["device"])
        self.assertEqual([issue["gui"] for issue in phone["layout"]["list"] if issue["kind"] == "cut"], ["Hud.Wide"])
        self.assertEqual(desktop["layout"]["issues"], 0)

    def test_two_players_act_on_each_other(self):
        trade = self.play(players=2, steps=[{"fire": "Gift", "args": "p2, 30"},
                                            {"wait": "p2:GetAttribute('Gems') == 130", "timeout": 5},
                                            {"as": 2, "click": "Reroll", "expect": "p2:GetAttribute('Rolls') == 1"},
                                            {"as": 2, "fire": "Gift", "args": "p1, 500"}],
                          watch={"p1": "p1:GetAttribute('Gems')", "rolls1": "p1:GetAttribute('Rolls')"}, report="full")
        self.assertTrue(trade["ok"], trade)
        self.assertEqual(trade["players"], ["p1 Player1 (-1)", "p2 Player2 (-2)"])
        self.assertEqual((trade["watch"]["p1"]["to"], trade["watch"]["rolls1"]["to"]), (70, 0))
        messages = [group["message"] for group in trade["problems"]["groups"]]
        self.assertIn("ServerScriptService.Main:24: not enough gems", messages)


@unittest.skipUnless(os.environ.get("SW_TEST_GPU") == "1", "set SW_TEST_GPU=1 on a machine with a GPU")
class VisualPlayTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.studio_dir = disposable_studio(self.root)
        self.enterContext(mock.patch.dict(os.environ, {"KIUSTUDIO_STUDIO_DIR": self.studio_dir}))
        self.game = FakeGame(self.root)

    def scenario(self, steps, *, place=SCRIPTED_PLACE, **fields):
        (self.root / "game.rbxlx").write_text(place, encoding="utf-8")
        return mcp.tool_play_test(self.game, {"file": "game.rbxlx", "device": "640x480", "steps": steps, **fields})

    def test_viewport_element_region_and_frame_count(self):
        synthetic_sky(self.studio_dir)
        # The HUD and its click handler need a player, but no avatar textures.
        players = '<string name="Name">Players</string>'
        self.assertEqual(SCRIPTED_PLACE.count(players), 1)
        place = SCRIPTED_PLACE.replace(players, players + '<bool name="CharacterAutoLoads">false</bool>')
        result = self.scenario([
            {"capture": True},
            {"click": [80, 98], "expect": "player:GetAttribute('Rolls') == 1"},
            {"capture": {"element": "Hud.RerollButton"}},
            {"capture": {"region": [0, 0, 200, 100], "scale": 1.5}},
        ], place=place)
        self.assertTrue(result["ok"], result)
        self.assertEqual([step["frames"] for step in result["steps"]], [1, 1, 2, 3])
        for shot, size in zip(result["visual"]["captures"], [(640, 480), (140, 40), (300, 150)], strict=True):
            data = Path(shot["path"]).read_bytes()
            self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
            self.assertEqual((int.from_bytes(data[16:20]), int.from_bytes(data[20:24])), size)

    def test_runtime_hit_and_occlusion(self):
        setup = """
local part = Instance.new("Part")
part.Name = "Target"
part.Anchored = true
part.Size = Vector3.new(3, 3, 3)
part.Position = Vector3.new(0, 400, 0)
part.Parent = workspace
local detector = Instance.new("ClickDetector")
detector.MaxActivationDistance = 2000
detector.Parent = part
detector.MouseClick:Connect(function() part:SetAttribute("Hit", true) end)
local camera = workspace.CurrentCamera
camera.CameraType = Enum.CameraType.Scriptable
camera.CFrame = CFrame.lookAt(Vector3.new(0, 400, 9), part.Position)
"""
        block = """
local blocker = workspace.Target:Clone()
blocker.Name = "Wall"
blocker.Position = Vector3.new(0, 400, 5)
blocker.Parent = workspace
"""
        result = self.scenario([
            {"run": setup, "on": "client"},
            {"click_3d": "Workspace.Target", "expect": "workspace.Target:GetAttribute('Hit')", "on": "client"},
            {"capture": {"focus": "Workspace.Target", "hud": False}},
            {"run": block, "on": "client"},
            {"click_3d": "Workspace.Target"},
            {"capture": True},
        ])
        self.assertFalse(result["ok"])
        self.assertEqual(result["failed_step"], 5, result)
        self.assertIn("occluded", result["steps"][-1]["why"])
        self.assertEqual(result["visual"]["frames"], 1)


class SeedFromRealTest(unittest.TestCase):
    def test_reads_only_and_reports_missing_keys(self):
        calls = []

        def read(store, key, scope):
            calls.append((store, key, scope))
            if key == "Missing_7":
                raise RuntimeError("404 NOT_FOUND")
            return {"value": {"Coins": 5}, "users": ["users/7"], "attributes": {"v": 2}, "revisionId": "r1"}

        seed, report = playtest.read_real_seed(read, [{"store": "PlayerData", "key": "Player_{user_id}"},
                                                      {"store": "Other", "key": "Missing_{user_id}", "scope": "s"}], 7)
        self.assertEqual(calls, [("PlayerData", "Player_7", "global"), ("Other", "Missing_7", "s")])
        self.assertEqual(seed, [{"store": "PlayerData", "scope": "global", "key": "Player_7", "value": {"Coins": 5},
                                 "user_ids": [7], "metadata": {"v": 2}}])
        self.assertEqual([item["copied"] for item in report], [True, False])
        with self.assertRaises(ValueError):
            playtest.read_real_seed(read, [{"store": "x"}], 7)

    def test_copies_drop_the_live_session_lock(self):
        locked = {"Data": {"Coins": 9}, "GlobalUpdates": [0, {}],
                  "MetaData": {"ProfileCreateTime": 1, "SessionLoadCount": 4, "ActiveSession": [1, "job", "id"],
                               "ForceLoadSession": [2, "job2"], "MetaTags": {}}}
        value, library = playtest.release_session_lock(locked)
        self.assertEqual(library, "ProfileStore/ProfileService")
        self.assertEqual(value["MetaData"], {"ProfileCreateTime": 1, "SessionLoadCount": 4, "MetaTags": {}})
        self.assertEqual(value["Data"], {"Coins": 9})
        self.assertIn("ActiveSession", locked["MetaData"], "the read value itself is not changed")
        free = {"Data": {}, "MetaData": {"SessionLoadCount": 1}}
        self.assertEqual(playtest.release_session_lock(free), (free, None))
        self.assertEqual(playtest.release_session_lock({"migrationVersion": 2, "lockId": "abc", "data": {"x": 1}}),
                         ({"migrationVersion": 2, "data": {"x": 1}}, "Lapis"))
        for plain in ({"MetaData": {"ActiveSession": 1}}, {"lockId": "a"}, 5, "text", [1]):
            self.assertEqual(playtest.release_session_lock(plain), (plain, None))
        seed, report = playtest.read_real_seed(lambda *_: {"value": locked}, [{"store": "S", "key": "k"}], 1)
        self.assertNotIn("ActiveSession", seed[0]["value"]["MetaData"])
        self.assertEqual(report[0]["session_lock_cleared"], "ProfileStore/ProfileService")

    def test_tool_copies_through_open_cloud_get_only(self):
        actions = []

        class Cloud:
            def datastore(self, universe, action, store=None, key=None, scope=None, *rest):
                actions.append((universe, action, store, key, scope))
                return {"value": [1, 2], "users": []}

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            place = root / "p.rbxl"
            place.write_bytes(b"x")
            game = SimpleNamespace(root=root, place=lambda name: "main", universe=lambda place: 99, cloud=Cloud,
                                   config={"play_test": {"seed": [{"store": "Data", "key": "u{user_id}"}]}})
            with mock.patch.object(playtest, "play_test", return_value={"ok": True}) as run:
                result = mcp.tool_play_test(game, {"file": str(place), "profile": "bug", "user": "123",
                                                   "seed_from_real": True})
            self.assertEqual(actions, [(99, "get", "Data", "u123", "global")])
            request = run.call_args.args[0]
            self.assertEqual((request["user"], request["seed"][0]["value"]), (123, [1, 2]))
            self.assertTrue(result["seeded_from_real"][0]["copied"])
            with self.assertRaisesRegex(mcp.ToolError, "profile and user"):
                mcp.tool_play_test(game, {"file": str(place), "seed_from_real": True})
            long_name = root / ("a" * 60 + ".rbxl")
            long_name.write_bytes(b"x")
            with mock.patch.object(playtest, "play_test", return_value={"ok": True}) as run:
                mcp.tool_play_test(game, {"file": str(long_name), "profile": "bug"})
            folder = Path(run.call_args.args[0]["profile_dir"])
            self.assertEqual((folder.parent.name, folder.name), ("file-" + "a" * 35, "bug"))


if __name__ == "__main__":
    unittest.main()
