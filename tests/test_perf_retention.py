"""Play a disposable place whose server Script keeps event connections, and a control that releases them."""

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from studioworkflow import playtest

if __package__:
    from .test_play_binary import native_play_binary
else:
    from test_play_binary import native_play_binary

SCRIPT = "RetentionFixture"
KEY = f"ServerScriptService.{SCRIPT}"
CYCLES = 32
PER_CYCLE = 5
# One second of game time each: four observations or more, and the Script is still cycling at the last one.
WAITS = 6
TRENDS = {"inconclusive", "steady", "rising", "settled", "falling", "varying"}

# Five more handlers on one BindableEvent every quarter of a second. Only the control disconnects the batch before.
SOURCE = """local ServerScriptService = game:GetService("ServerScriptService")

local CYCLES = @CYCLES@
local CONNECTIONS_PER_CYCLE = @PER_CYCLE@
local CYCLE_SECONDS = 0.25
local RELEASE_PREVIOUS = @RELEASE@

local signal = Instance.new("BindableEvent")
signal.Name = "RetentionSignal"
signal.Parent = ServerScriptService

local handlerCalls = 0
local function onSignal()
    handlerCalls += 1
end

local batches = {}
local connected = 0
local released = 0

for cycle = 1, CYCLES do
    local batch = table.create(CONNECTIONS_PER_CYCLE)
    for index = 1, CONNECTIONS_PER_CYCLE do
        batch[index] = signal.Event:Connect(onSignal)
    end
    batches[cycle] = batch
    connected += CONNECTIONS_PER_CYCLE

    local previous = batches[cycle - 1]
    if RELEASE_PREVIOUS and previous then
        for _, connection in previous do
            connection:Disconnect()
        end
        released += #previous
    end

    workspace:SetAttribute("RetentionCycles", cycle)
    task.wait(CYCLE_SECONDS)
end

-- every handler still connected answers once
signal:Fire()
task.wait()

workspace:SetAttribute("RetentionConnected", connected)
workspace:SetAttribute("RetentionReleased", released)
workspace:SetAttribute("RetentionHandlerCalls", handlerCalls)
workspace:SetAttribute("RetentionDone", true)
"""

PLACE = """<roblox version="4">
  <Item class="Workspace" referent="W"><Properties><string name="Name">Workspace</string></Properties></Item>
  <Item class="Players" referent="P"><Properties><string name="Name">Players</string></Properties></Item>
  <Item class="ServerScriptService" referent="S"><Properties><string name="Name">ServerScriptService</string></Properties>
    <Item class="Script" referent="M"><Properties><string name="Name">@SCRIPT@</string><ProtectedString name="Source"><![CDATA[@SOURCE@]]></ProtectedString></Properties></Item>
  </Item>
</roblox>
"""

# Runs after the measured steps. The Script ends about two seconds of game time later; the wait is bounded.
PROBE = """for _ = 1, 100 do
    if workspace:GetAttribute("RetentionDone") then
        break
    end
    task.wait(0.1)
end

return {
    done = workspace:GetAttribute("RetentionDone") == true,
    cycles = workspace:GetAttribute("RetentionCycles"),
    connected = workspace:GetAttribute("RetentionConnected"),
    released = workspace:GetAttribute("RetentionReleased"),
    handlerCalls = workspace:GetAttribute("RetentionHandlerCalls"),
}
"""


class PerfRetentionTest(unittest.TestCase):
    """Needs the built binary. The places are generated locally, no network."""

    def setUp(self):
        self.binary = native_play_binary()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def play(self, name, *, release):
        source = (SOURCE.replace("@CYCLES@", str(CYCLES)).replace("@PER_CYCLE@", str(PER_CYCLE))
                  .replace("@RELEASE@", "true" if release else "false"))
        place = self.root / f"{name}.rbxlx"
        place.write_text(PLACE.replace("@SCRIPT@", SCRIPT).replace("@SOURCE@", source), encoding="utf-8")
        request = {"file": str(place), "seconds": 10, "real_seconds": 30, "allow_http": False,
                   "steps": [{"wait": 1, "times": WAITS}], "probe": PROBE, "perf": True}
        env = {key: value for key, value in os.environ.items()
               if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "LANG", "LC_ALL"}}
        # The binary keeps its local stores under the temporary folder of its environment.
        env.update(dict.fromkeys(("HOME", "USERPROFILE", "TEMP", "TMP", "TMPDIR"), str(self.root)))
        env.update(KIU_LOCAL_STORES="1", RAYON_NUM_THREADS="1", CARGO_BUILD_JOBS="1")
        completed = subprocess.run([str(self.binary)], cwd=self.root, env=env, input=json.dumps(request),
                                   capture_output=True, text=True, encoding="utf-8", timeout=60,
                                   creationflags=playtest.NO_WINDOW)
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        return json.loads(completed.stdout)

    def measured(self, result, *, released):
        """The scenario ended, the game itself counted the work, and the report covers the steps."""
        self.assertTrue(result["ok"], result.get("stopped"))
        self.assertEqual(result["stopped"], "steps done")
        self.assertEqual([step["ok"] for step in result["steps"]], [True])
        total = CYCLES * PER_CYCLE
        self.assertEqual(result["probe"].get("value"), {
            "done": True, "cycles": CYCLES, "connected": total, "released": released,
            "handlerCalls": total - released}, result["probe"])
        self.assertIn("perf", result, "this play_test has no perf collector")
        perf = result["perf"]
        self.assertGreaterEqual(result["time"]["played"], WAITS)
        self.assertEqual(perf["frames"], round(result["time"]["played"] * 60))
        frames = perf["trends"]["frames"]
        self.assertGreaterEqual(len(frames), 4)
        self.assertEqual(frames, sorted(set(frames)))
        self.assertEqual(frames[-1], perf["frames"])
        return perf

    def test_kept_connections_are_blamed_on_the_place_script_and_released_ones_are_not(self):
        growing = self.measured(self.play("growing", release=False), released=0)
        control = self.measured(self.play("control", release=True), released=(CYCLES - 1) * PER_CYCLE)
        frames = growing["trends"]["frames"]
        self.assertEqual(control["trends"]["frames"], frames)

        named = [row for row in growing["trends"]["suspects"] if row["vm"] == "server" and row["key"] == KEY]
        self.assertEqual([row["what"] for row in named], ["connections_by_script"])
        suspect = named[0]
        values = suspect["values"]
        known = [value for value in values if value is not None]
        self.assertEqual(len(values), len(frames))
        self.assertEqual(suspect["observations"], len(known))
        self.assertGreaterEqual(len(known), 4)

        # Whole batches only, never fewer than before, and still more at the last observation.
        self.assertTrue(all(value % PER_CYCLE == 0 and PER_CYCLE <= value <= CYCLES * PER_CYCLE for value in known),
                        known)
        self.assertEqual(known, sorted(known))
        self.assertGreaterEqual(sum(later > earlier for earlier, later in zip(known, known[1:])), 3)
        self.assertGreater(known[-1], known[-2])
        self.assertEqual((suspect["first"], suspect["last"], suspect["growth"]),
                         (known[0], known[-1], known[-1] - known[0]))

        # The VM total holds the Script's connections at every observation.
        whole = growing["trends"]["series"]["server_connections"]["values"]
        self.assertEqual(len(whole), len(values))
        self.assertTrue(all(total >= part for total, part in zip(whole, values) if None not in (total, part)),
                        (whole, values))

        # A suspect is where to look. The report says so itself and gives the heap as context only.
        self.assertIn(suspect["heap"], TRENDS)
        self.assertIn("not proof of a leak", growing["trends"]["note"])

        # The same Script, releasing each batch a cycle later, is named by no suspect.
        self.assertEqual([row for row in control["trends"]["suspects"] if row["key"] == KEY], [])
        self.assertLess(control["metrics"]["server_connections_last"], growing["metrics"]["server_connections_last"])


if __name__ == "__main__":
    unittest.main()
