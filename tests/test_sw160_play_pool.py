"""Disposable check sessions and bounded mock worker pipes."""

import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from studioworkflow import play_pool, play_pool_scripts, play_process, playtest

if __package__:
    from .test_playtest import _NativePlay
else:
    from test_playtest import _NativePlay


class CheckContracts(unittest.TestCase):
    def test_reject_effects_before_preparing_sources(self):
        prepare = mock.Mock()
        for fields in ({"profile_dir": "data"}, {"seed": []}, {"reset_profile": True}, {"allow_http": True},
                       {"asset_auth": "studio"}, {"asset_account": "studio"}, {"perf": True}, {"user": 1},
                       {"players": [None, "Visitor"]}, {"steps": [{"capture": True}]},
                       {"force": 1}, {"force": "true"}, {"capture_dir": "output"}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                playtest.Job({"file": "p.rbxl", "mode": "check", **fields}, prepare=prepare)
        prepare.assert_not_called()

    def test_check_requires_explicit_confirmation_and_reconciles_console(self):
        request = {"file": "p.rbxl", "mode": "check", "_binary": "unused", "force": True}
        with mock.patch.object(playtest, "studio_folder", return_value=None), \
                mock.patch.object(play_process, "run") as call:
            report = {"ok": True, "stopped": "steps done"}
            call.return_value = subprocess.CompletedProcess([], 0, json.dumps(report), "")
            with self.assertRaisesRegex(RuntimeError, "render-free"):
                playtest.play_test(request)
            payload = json.loads(call.call_args.kwargs["input"])
            self.assertNotIn("file", payload)
            self.assertIs(payload["private_guest_v1"]["force"], True)
            report.update(mode="check", problems={"errors": 1})
            call.return_value = subprocess.CompletedProcess([], 0, json.dumps(report), "")
            self.assertFalse(playtest.play_test(request)["ok"])
            report.update(problems={}, probe={"finished": False})
            call.return_value = subprocess.CompletedProcess([], 0, json.dumps(report), "")
            self.assertFalse(playtest.play_test(dict(request, probe="true"))["ok"])

    def test_verdict_counts_all_devices_and_caps_samples(self):
        report = {"ok": True, "log": "report.json", "visual": {"captures": [{"path": str(i)} for i in range(10)]},
                  "runs": [{"ok": True, "error_count": 9, "errors": [{"message": "A\ntrace"}]},
                           {"ok": False, "device": "phone", "failed_step": 2, "problems": {
                               "errors": 5, "groups": [{"level": "error", "message": "B" * 999}] * 5}}]}
        answer = playtest.verdict(report)
        self.assertFalse(answer["ok"])
        self.assertEqual(answer["error_count"], 14)
        self.assertEqual(answer["failed_step"], 2)
        self.assertEqual(answer["failed_device"], "phone")
        self.assertEqual(answer["png"], ["0", "1", "2"])
        self.assertEqual(answer["log"], "report.json")
        self.assertEqual(len(answer["errors"]), 3)
        self.assertEqual(answer["errors"][0]["message"], "A")
        self.assertLessEqual(len(answer["errors"][1]["message"]), 160)
        self.assertNotIn("runs", answer)

    def test_legacy_cache_is_bounded_and_not_used_for_support(self):
        with tempfile.TemporaryDirectory() as root:
            area = playtest.CaptureArea(Path(root) / ".studio-workflow" / "captures")
            area.assets.mkdir(parents=True)
            for n in range(90):
                (area.assets / str(n)).touch()
            with mock.patch.object(playtest, "_plain", wraps=playtest._plain) as check:
                area.inspect()
                area.inspect()
                self.assertLess(check.call_count, 85)
            request = {"file": "p.rbxl", "capture_dir": str(area.captures / "run-12345678")}
            payload = json.loads(playtest._private_guest(request, json.dumps(request)))
            self.assertEqual(payload, {"private_guest_v1": request})


class WorkerClose(unittest.TestCase):
    def test_a_second_close_never_closes_the_job_handle_again(self):
        worker = play_pool._Worker(None)
        tree = worker.close_tree = mock.Mock()
        process = worker.process = mock.Mock(returncode=None)
        process.wait.side_effect = subprocess.TimeoutExpired("play_test", 0)
        with self.assertRaisesRegex(RuntimeError, "cleanup"):
            worker.close()
        process.returncode = 1
        worker.close()
        tree.assert_called_once_with()
        self.assertIsNone(worker.process)


class PoolContracts(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.binary = self.root / "mock"
        self.binary.touch()
        self.place = self.root / "input.rbxl"
        self.place.touch()
        self.request = {"file": str(self.place), "mode": "check"}
        self.env = {"TMPDIR": "scratch"}
        self.enterContext(mock.patch.object(play_pool, "_workers", []))
        self.enterContext(mock.patch.object(play_pool, "_unsupported_studio", {}))
        self.enterContext(mock.patch.object(play_pool, "_support", {}))
        self.enterContext(mock.patch.object(play_pool, "_large", return_value=None))
        self.enterContext(mock.patch.object(play_pool._Worker, "close"))
        self.enterContext(mock.patch.object(play_pool.threading, "Timer"))
        self.addCleanup(play_pool.close_idle)
        self.job = SimpleNamespace(workspace=self.root, result=None, lock=threading.Lock(), _io_ready=threading.Event(),
                                   raise_if_cancelled=mock.Mock())

    def dispatch(self):
        return play_pool.run(self.job, [str(self.binary)], self.request, json.dumps(self.request),
                             time.monotonic() + 10, self.env)

    def studio(self, **fields):
        request = dict(self.request, mode="play", asset_auth="studio", **fields)
        return play_pool.run(self.job, [str(self.binary), "--asset-auth", "studio"], request,
                             json.dumps(request), time.monotonic() + 30, self.env)

    @staticmethod
    def start_worker(worker, *args):
        worker.process = mock.Mock()
        worker.process.poll.return_value = None
        return True

    def test_a_process_that_ends_slowly_does_not_take_its_report_back(self):
        short = {"ok": False, "asset_auth": "studio", "render_incomplete": True}
        frames = [{"seq": 1, "prepared": True}, {"seq": 1, "retire": True, "why": "engine fault", "result": short}]
        reaped = threading.Event()
        tries = [RuntimeError("cleanup"), RuntimeError("cleanup"), None]

        def close(*_):
            error = tries.pop(0)
            if error:
                raise error
            reaped.set()

        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange", side_effect=frames), \
                mock.patch.object(play_pool._Worker, "close", side_effect=close):
            self.assertEqual(self.studio()[1], short)
            self.assertTrue(reaped.wait(30))
        self.assertFalse(play_pool._workers)
        # Without a report the failure is still told. The thread that tries again has to end with this test.
        reaped.clear()
        tries += [RuntimeError("cleanup"), None]
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange", side_effect=play_process.MissingReport("none", 1)), \
                mock.patch.object(play_pool._Worker, "close", side_effect=close):
            with self.assertRaisesRegex(RuntimeError, "cleanup"):
                self.studio()
            self.assertTrue(reaped.wait(30))

    def test_silent_studio_binary_is_skipped_until_replaced(self):
        with mock.patch.object(play_pool, "_windows_slot", return_value=lambda: None), \
                mock.patch.object(play_process, "_windows_job"), mock.patch.object(play_process, "own_group"), \
                mock.patch.object(play_pool.tempfile, "TemporaryDirectory", return_value=SimpleNamespace(name=str(self.root))), \
                mock.patch.object(subprocess, "Popen") as launch, \
                mock.patch.object(play_pool._Worker, "exchange", side_effect=subprocess.TimeoutExpired("play_test", 2)):
            self.assertIs(self.studio(), False)
            self.assertIsNone(self.studio())
            launch.assert_called_once()
            guest = play_pool._take(self.key())
            self.assertIsNotNone(guest)
            play_pool._release(guest, False)
            self.binary.write_bytes(b"updated")
            self.assertIs(self.studio(), False)
            self.assertEqual(launch.call_count, 2)

    def test_slow_start_expires_after_ten_minutes_but_an_old_protocol_does_not(self):
        with mock.patch.object(play_pool, "_windows_slot", return_value=lambda: None), \
                mock.patch.object(play_process, "_windows_job"), mock.patch.object(play_process, "own_group"), \
                mock.patch.object(play_pool.tempfile, "TemporaryDirectory", return_value=SimpleNamespace(name=str(self.root))), \
                mock.patch.object(subprocess, "Popen") as launch, \
                mock.patch.object(play_pool.time, "monotonic", return_value=50) as clock, \
                mock.patch.object(play_pool._Worker, "exchange",
                                  side_effect=[subprocess.TimeoutExpired("play_test", 2), {"serve": 1}]):
            self.assertIs(self.studio(), False)
            clock.return_value = 649
            self.assertIsNone(self.studio())
            launch.assert_called_once()
            clock.return_value = 650
            self.assertIs(self.studio(), False)
            clock.return_value = 90_000
            self.assertIsNone(self.studio())
            self.assertEqual(launch.call_count, 2)

    def test_studio_reuse_requires_same_workspace_place_and_channel(self):
        key = self.key(mode="play", asset_auth="studio")
        self.assertIsNotNone(key)
        self.assertNotEqual(key, self.key(mode="play"))
        self.assertNotEqual(key, self.key(mode="play", asset_auth="studio", asset_place_id=1))
        other = self.root / "other.rbxl"
        other.touch()
        self.assertNotEqual(key, self.key(mode="play", asset_auth="studio", file=str(other)))
        with play_pool.guest_support(key, self.env) as env:
            self.assertNotIn("SW_PLAY_GUEST_SUPPORT", env)
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            exchange.side_effect = [frame for n in (1, 2) for frame in (
                {"seq": n, "prepared": True},
                {"seq": n, "retire": False, "result": {"ok": True, "asset_auth": "studio", "run": n}},
            )] + [{"seq": 3, "retire": True, "retry_fresh": True}]
            self.assertEqual(self.studio()[1]["run"], 1)
            worker, = play_pool._workers
            self.assertEqual(self.studio()[1]["run"], 2)
            self.assertEqual(worker.count, 2)
            self.assertEqual(json.loads(exchange.call_args_list[-2].args[1])["workspace"], key.workspace[0])
            self.assertEqual(json.loads(exchange.call_args.args[1]), {"start": 2})
            self.assertIs(self.studio(), False)
            self.assertFalse(play_pool._workers)
            worker.close.assert_called_once()

    def test_studio_parallel_runs_use_distinct_processes_and_expire(self):
        key = self.key(mode="play", asset_auth="studio")
        first, second = play_pool._take(key), play_pool._take(key)
        self.assertIsNot(first, second)
        play_pool._release(first, True)
        play_pool._release(second, True)
        self.assertEqual(play_pool._workers, [first])
        first.used -= play_pool.IDLE_SECONDS
        next_worker = play_pool._take(key)
        self.assertIsNot(first, next_worker)
        self.assertNotIn(first, play_pool._workers)
        play_pool._release(next_worker, False)

    def test_studio_crash_reaps_worker_before_isolated_fallback(self):
        folder = self.root / "captures"
        folder.mkdir()
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            exchange.side_effect = play_process.MissingReport("worker died", 1)
            self.assertIs(self.studio(), False)
            self.assertFalse(play_pool._workers)
            exchange.side_effect = subprocess.TimeoutExpired("play_test", 1)
            self.assertIs(self.studio(capture_dir=str(folder)), False)
            self.assertFalse(play_pool._workers)
            (folder / "frame-001.png").touch()
            with self.assertRaises(subprocess.TimeoutExpired):
                self.studio(capture_dir=str(folder))
            self.assertFalse(play_pool._workers)

    def test_after_start_neither_crash_nor_retry_frame_repeats_the_game(self):
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            for failure in (play_process.MissingReport("worker died", 1), subprocess.TimeoutExpired("play_test", 1),
                            {"seq": 1, "retire": True, "retry_fresh": True}):
                exchange.side_effect = [{"seq": 1, "prepared": True}, failure]
                with self.assertRaises((play_process.MissingReport, subprocess.TimeoutExpired)):
                    self.studio()
                self.assertEqual(json.loads(exchange.call_args.args[1]), {"start": 1})
                self.assertFalse(play_pool._workers)

    def test_studio_discards_oversized_process(self):
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            exchange.side_effect = [
                {"seq": 1, "prepared": True},
                {"seq": 1, "retire": False, "result": {"ok": True, "asset_auth": "studio"}},
            ]
            play_pool._large.return_value = "memory 1600 MB"
            code, report, _ = self.studio()
            self.assertEqual((code, report["worker_retired"]), (0, "memory 1600 MB"))
            self.assertFalse(play_pool._workers)

    def test_a_process_still_freeing_its_place_is_measured_after_the_answer(self):
        play_pool._large.return_value = "memory 1600 MB"
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            def answer(seq):
                # The clock of Windows moves every 16 ms before Python 3.13. Two real Plays never end that close.
                now = time.monotonic()
                while time.monotonic() == now:
                    time.sleep(0.001)
                exchange.side_effect = [{"seq": seq, "retire": False, "settling": True, "result": {"ok": True}}]
                self.assertEqual(self.dispatch(), (0, {"ok": True}, ""))
                seconds, expire, arguments = play_pool.threading.Timer.call_args.args
                self.assertEqual((seconds, arguments[2]), (play_pool.SETTLE_SECONDS, True))
                return lambda: expire(*arguments)

            late = answer(1)
            check = answer(2)
            late()
            self.assertEqual(len(play_pool._workers), 1, "a run that came since has its own check")
            check()
            self.assertFalse(play_pool._workers)
            play_pool._large.return_value = None
            answer(1)()
            self.assertEqual(len(play_pool._workers), 1)
            seconds, expire, arguments = play_pool.threading.Timer.call_args.args
            self.assertEqual((len(arguments), round(seconds)), (2, play_pool.IDLE_SECONDS))
            expire(*arguments)
            self.assertFalse(play_pool._workers)

    def test_a_play_soon_after_another_does_not_start_in_a_process_over_the_limit(self):
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            def answer(seq):
                exchange.side_effect = [{"seq": seq, "retire": False, "settling": True, "result": {"ok": True}}]
                self.assertEqual(self.dispatch(), (0, {"ok": True}, ""))
                return next(iter(play_pool._workers))

            first = answer(1)
            play_pool._large.return_value = "memory 1600 MB"
            self.assertIs(answer(2), first, "its place can still be leaving")
            first.used -= play_pool.SETTLED_SECONDS
            self.assertIsNot(answer(1), first)

    def test_a_failed_test_keeps_its_process_and_a_process_in_doubt_says_why_it_ended(self):
        short = {"ok": False, "steps_ok": True, "render_incomplete": True, "assets_failed": 3}
        failed = {"ok": False, "failed_step": 2, "error_count": 1, "errors": [{"message": "boom"}]}
        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            for seq, result in enumerate((short, failed, {"ok": True}, short), 1):
                exchange.side_effect = [{"seq": seq, "retire": False, "result": dict(result)}]
                self.assertEqual(self.dispatch(), (0, result, ""))
            worker, = play_pool._workers
            self.assertEqual(worker.count, 4)
            for frame, why in (({"retire": True, "why": "engine fault"}, "engine fault"),
                               ({"retire": True, "why": "Sent: \"x\""}, "told by play_test"),
                               ({"retire": True}, "told by play_test"), ({"retire": False}, "run error")):
                seq = 1 + (worker.count if worker in play_pool._workers else 0)
                result = {"ok": False, **({"error": "boom"} if why == "run error" else {})}
                exchange.side_effect = [{"seq": seq, **frame, "result": result}]
                self.assertEqual(self.dispatch()[1]["worker_retired"], why)
                self.assertFalse(play_pool._workers)

    def test_a_slow_start_on_a_busy_computer_still_serves(self):
        def answer(worker, job, payload, deadline):
            if deadline - time.monotonic() < 5:
                raise subprocess.TimeoutExpired("play_test", 0)
            return {"serve": 2, "asset_auth": "studio"}

        worker = play_pool._Worker(self.key(mode="play", asset_auth="studio"))
        self.enterContext(mock.patch.object(play_pool, "_windows_slot", return_value=mock.Mock()))
        with mock.patch.object(play_pool.subprocess, "Popen"), mock.patch.object(play_process, "_windows_job"), \
                mock.patch.object(play_process, "own_group"), mock.patch.object(play_pool._Worker, "exchange", answer):
            self.assertTrue(worker.start(self.job, [str(self.binary)], self.env, time.monotonic() + 60))
        self.assertFalse(play_pool._unsupported_studio)
        worker.scratch.cleanup()

    def test_a_kept_process_that_ends_by_its_limits_says_which(self):
        def answer(worker, *_):
            return {"seq": worker.count, "retire": False, "result": {"ok": True}}

        with mock.patch.object(play_pool._Worker, "start", self.start_worker), \
                mock.patch.object(play_pool._Worker, "exchange", answer):
            self.assertNotIn("worker_retired", self.dispatch()[1])
            worker, = play_pool._workers
            worker.count = play_pool.MAX_JOBS - 1
            self.assertEqual(self.dispatch()[1]["worker_retired"], "run limit")
            self.dispatch()
            worker, = play_pool._workers
            with mock.patch.object(play_pool, "MAX_SECONDS", 0), mock.patch.object(play_pool, "_take", return_value=worker):
                worker.busy = True
                self.assertEqual(self.dispatch()[1]["worker_retired"], "age limit")
            self.job.one_use_place = True
            self.assertEqual(self.dispatch()[1]["worker_retired"], "live export used once")
        self.assertFalse(play_pool._workers)

    def test_waiting_processes_stay_few_short_and_small(self):
        self.assertLessEqual((play_pool.IDLE_SECONDS, play_pool.MAX_WORKSPACE, play_pool.MAX_TOTAL), (60, 2, 4))
        self.assertLessEqual(play_pool.MAX_RESIDENT, 1536 << 20)

    def key(self, **fields):
        return play_pool._key(self.root, str(self.binary), dict(self.request, **fields), self.env)

    def test_isolation_and_invalidation(self):
        first = self.key()
        self.assertNotEqual(first, self.key(mode="play"))
        for fields in ({"asset_auth": "studio"}, {"asset_account": "studio"}, {"profile_dir": "profile"},
                       {"allow_http": True}, {"seed": []}, {"perf": True}, {"replication_v1": {}}):
            self.assertIsNone(self.key(**fields))
        self.binary.write_bytes(b"new version")
        self.assertNotEqual(first, self.key())

    def test_capacity_and_expiry(self):
        key = self.key()
        a, b = play_pool._take(key), play_pool._take(key)
        self.assertIsNotNone(b)
        self.assertIsNone(play_pool._take(key))
        play_pool._release(a, True)
        stamp = a.used
        self.assertIs(play_pool._take(key), a)
        play_pool._expire(a, stamp)
        self.assertIn(a, play_pool._workers)
        play_pool._release(a, True)
        play_pool._expire(a, a.used)
        self.assertNotIn(a, play_pool._workers)
        play_pool._release(b, False)

    def test_guest_support_survives_recycling_but_offline_never_uses_it(self):
        key = self.key(mode="play")
        with play_pool.guest_support(key, self.env) as first:
            path = Path(first["SW_PLAY_GUEST_SUPPORT"])
        self.assertTrue(path.is_dir())
        with play_pool.guest_support(key, self.env) as second:
            self.assertEqual(first, second)
            play_pool._discard_support(key, play_pool._support[key])
            self.assertTrue(path.is_dir())
        for excluded in (None, self.key()):
            with play_pool.guest_support(excluded, self.env) as offline:
                self.assertNotIn("SW_PLAY_GUEST_SUPPORT", offline)
        play_pool._discard_support(key, play_pool._support[key])
        self.assertFalse(path.exists())

    def test_frames_are_bounded_and_exactly_one_line(self):
        for data in (b'{}', b'{}\n{}\n', b'{"a":100}\n', b'\xff\n'):
            with self.assertRaises(ValueError):
                play_pool._line(SimpleNamespace(stdout=io.BytesIO(data)), 8)
        self.assertEqual(play_pool._line(SimpleNamespace(stdout=io.BytesIO(b'{}\n')), 3), {})

    def test_startup_can_fall_back_but_not_an_uncertain_execution(self):
        with mock.patch.object(play_pool._Worker, "start", return_value=False):
            self.assertIs(self.dispatch(), False)
        self.assertFalse(play_pool._workers)

        def started(worker, *args):
            worker.process = mock.Mock()
            worker.process.poll.return_value = None
            return True

        with mock.patch.object(play_pool._Worker, "start", started), \
                mock.patch.object(play_pool._Worker, "exchange") as exchange:
            exchange.side_effect = subprocess.TimeoutExpired("play_test", 1)
            with self.assertRaises(subprocess.TimeoutExpired):
                self.dispatch()
            self.assertFalse(play_pool._workers)
            exchange.side_effect = None
            exchange.return_value = {"seq": 2, "retire": False, "result": {"ok": True}}
            with self.assertRaises(play_process.MissingReport):
                self.dispatch()
            self.assertFalse(play_pool._workers)
            exchange.return_value = {"seq": 1, "retire": True, "result": {"ok": False}}
            self.assertEqual(self.dispatch()[0], 0)
            self.assertFalse(play_pool._workers)

    def test_cancel_wakes_only_its_active_exchange(self):
        worker = play_pool._Worker(self.key())
        worker.process = mock.Mock()
        self.job.cancelled = False
        self.job.raise_if_cancelled = lambda: playtest.Job.raise_if_cancelled(self.job)
        gate = threading.Event()

        def read(_):
            playtest.Job.cancel(self.job)
            gate.wait(1)
            return b""

        worker.process.stdout.read.side_effect = read
        try:
            with self.assertRaises(playtest.Cancelled):
                worker.exchange(self.job, None, time.monotonic() + 2)
        finally:
            gate.set()
            worker.io.join(2)
        self.assertFalse(worker.io.is_alive())
        self.assertIsNone(self.job.process)
        worker.process.kill.assert_not_called()


class ScriptSnapshots(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.source = self.root / "studio" / "demo" / "Files"
        self.name = Path("ServerScriptService/Main.legacy.luau")
        self.file = self.source / self.name
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"before")
        (self.file.parent / "Other.legacy.luau").write_bytes(b"constant")
        self.job = SimpleNamespace(request={"local_scripts": str(self.source)}, workspace=self.root,
                                   cancelled=False, raise_if_cancelled=mock.Mock(), result={"ok": True})
        self.enterContext(mock.patch.object(play_pool_scripts, "_slots", {}))
        self.enterContext(mock.patch.object(play_pool_scripts.threading, "Timer"))
        self.addCleanup(self.expire)

    def expire(self):
        for key, slot in list(play_pool_scripts._slots.items()):
            if slot is not None:
                play_pool_scripts._expire(key, *slot)

    def test_snapshot_only_copies_deltas_and_handles_same_size_same_mtime(self):
        with play_pool_scripts.snapshot(self.job) as folder:
            self.assertEqual((Path(folder) / self.name).read_bytes(), b"before")
        inputs = play_pool_scripts.inputs
        with mock.patch.object(inputs, "snapshot_scripts", wraps=inputs.snapshot_scripts) as copy:
            with play_pool_scripts.snapshot(self.job) as same:
                self.assertEqual(same, folder)
            copy.assert_not_called()
            stamp = self.file.stat()
            self.file.write_bytes(b"edited")
            os.utime(self.file, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            with play_pool_scripts.snapshot(self.job) as changed:
                self.assertEqual(changed, folder)
                self.assertEqual((Path(changed) / self.name).read_bytes(), b"edited")
            self.assertEqual(copy.call_args.args[-1], ["Files/" + self.name.as_posix()])
            self.file.unlink()
            with play_pool_scripts.snapshot(self.job) as rebuilt:
                self.assertFalse((Path(rebuilt) / self.name).exists())

    def test_parallel_and_authenticated_snapshots_never_share_or_overwrite(self):
        with play_pool_scripts.snapshot(self.job) as held:
            self.file.write_bytes(b"edited")
            with play_pool_scripts.snapshot(self.job) as concurrent:
                self.assertNotEqual(held, concurrent)
                self.assertEqual((Path(held) / self.name).read_bytes(), b"before")
                self.assertEqual((Path(concurrent) / self.name).read_bytes(), b"edited")
        self.job.request["asset_auth"] = "studio"
        with play_pool_scripts.snapshot(self.job) as account:
            self.assertNotEqual(held, account)
        self.assertFalse(Path(account).exists())
        self.job.request.pop("asset_auth")
        with self.assertRaisesRegex(RuntimeError, "interrupted"), play_pool_scripts.snapshot(self.job):
            raise RuntimeError("interrupted")
        self.assertFalse(Path(held).exists())
        self.assertFalse(play_pool_scripts._slots)


class NativeResidentCheck(_NativePlay):
    def setUp(self):
        super().setUp()
        self.place = self.root / "case.rbxlx"
        self.place.write_text(
            '<roblox version="4"><Item class="Workspace" referent="W"><Properties>'
            '<string name="Name">Workspace</string></Properties></Item>'
            '<Item class="ServerScriptService" referent="S"><Properties>'
            '<string name="Name">ServerScriptService</string></Properties>'
            '<Item class="Script" referent="M"><Properties><string name="Name">Main</string>'
            '<ProtectedString name="Source">workspace:SetAttribute("N", 1)</ProtectedString>'
            '</Properties></Item></Item></roblox>', encoding="utf-8")
        self.addCleanup(play_pool.close_idle, self.root)

    def check(self, **options):
        job = playtest.Job({"file": str(self.place), "_binary": str(self.binary), "mode": "check",
                            "seconds": 1, **options}, workspace=self.root)
        if not job.wait(90):
            job.cancel()
            self.assertTrue(job.wait(30))
            self.fail("resident check did not finish")
        self.assertIsNone(job.error)
        self.assertTrue(job.result["ok"], job.result)
        self.assertNotIn("visual", job.result)
        return job.result

    def test_reuse_bypass_and_same_size_replacement(self):
        first = self.check()
        self.assertFalse(first["place_cache_hit"])
        self.assertTrue(self.check()["reused"])
        self.assertNotIn("reused", self.check(force=True))
        self.assertNotIn("reused", self.check(seconds=2))
        before = self.place.stat()
        data = self.place.read_bytes().replace(b'"N", 1', b'"N", 2')
        self.place.write_bytes(data)
        os.utime(self.place, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(self.check(seconds=2)["place_cache_hit"])

    def test_overlay_content_invalidates_cached_check_with_same_size_and_mtime(self):
        folder = self.root / "studio" / "case" / "Files"
        name = "ServerScriptService/Main.legacy.luau"
        script = folder / name
        script.parent.mkdir(parents=True)
        script.write_bytes(b'workspace:SetAttribute("N", 1)')
        options = {"local_scripts": str(folder)}
        key = (folder, True)

        def release_snapshot():
            with play_pool_scripts._lock:
                slot = play_pool_scripts._slots.get(key)
            if slot is not None:
                slot[1].cancel()
                play_pool_scripts._expire(key, *slot)

        self.addCleanup(release_snapshot)
        first = self.check(**options)
        self.assertIs(first["place_cache_hit"], False)
        self.assertNotIn("reused", first)
        self.assertEqual(first["local_scripts"]["same"], 1)
        directory, _ = play_pool_scripts._slots[key]
        self.assertIs(self.check(**options)["reused"], True)

        before = script.stat()
        script.write_bytes(b'workspace:SetAttribute("N", 2)')
        os.utime(script, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = script.stat()
        self.assertEqual((after.st_size, after.st_mtime_ns), (before.st_size, before.st_mtime_ns))
        updated = self.check(**options)
        self.assertIs(play_pool_scripts._slots[key][0], directory)
        self.assertIs(updated["place_cache_hit"], True)
        self.assertNotIn("reused", updated)
        self.assertEqual(updated["local_scripts"]["changed"], [name])
        repeated = self.check(**options)
        self.assertIs(repeated["reused"], True)
        self.assertEqual(repeated["local_scripts"], updated["local_scripts"])

        without_overlay = self.check()
        self.assertIs(without_overlay["place_cache_hit"], True)
        self.assertNotIn("reused", without_overlay)
        self.assertNotIn("local_scripts", without_overlay)

    def test_overlay_updates_and_is_removed_between_sessions(self):
        folder = self.root / "Files"
        script = folder / "ServerScriptService" / "Main.legacy.luau"
        script.parent.mkdir(parents=True)
        probe = 'workspace:GetAttribute("N")'
        for value in (2, 3):
            script.write_text(f'workspace:SetAttribute("N", {value})', encoding="utf-8")
            result = self.check(local_scripts=str(folder), probe=probe)
            self.assertEqual(result["probe"]["value"], value)
            self.assertNotIn("reused", result)
        final = self.check(probe=probe)
        self.assertTrue(final["place_cache_hit"])
        self.assertEqual(final["probe"]["value"], 1)
        self.assertNotIn("local_scripts", final)


class NativeWarmProcess(_NativePlay):
    """A Play that fails keeps its process, and the next Play there equals one in a new process."""

    MESS = ('_G.Left = 1; shared.Left = 1; workspace.Gravity = 1; workspace.Main.Color = Color3.new(1, 0, 0)'
            ' Instance.new("Folder", workspace).Name = "Left"'
            ' game:GetService("DataStoreService"):GetDataStore("Saves"):SetAsync("coins", 9)'
            ' task.spawn(function() while true do task.wait() workspace:SetAttribute("N", 50) end end) ')
    PROBE = ('local names = {} for _, item in workspace:GetChildren() do table.insert(names, item.Name) end'
             ' table.sort(names) return {n = workspace:GetAttribute("N"), names = names, gravity = workspace.Gravity,'
             ' left = _G.Left or shared.Left or "none", color = tostring(workspace.Main.Color),'
             ' saved = game:GetService("DataStoreService"):GetDataStore("Saves"):GetAsync("coins") or "none"}')

    def setUp(self):
        super().setUp()
        self.place = self.root / "case.rbxlx"
        text = '<string name="Name">{}</string>'
        self.place.write_text(
            f'<roblox version="4"><Item class="Workspace" referent="W"><Properties>{text.format("Workspace")}</Properties>'
            f'<Item class="Part" referent="P"><Properties>{text.format("Main")}<bool name="Anchored">true</bool>'
            '<Vector3 name="size"><X>20</X><Y>1</Y><Z>20</Z></Vector3></Properties></Item></Item>'
            f'<Item class="StarterGui" referent="G"><Properties>{text.format("StarterGui")}</Properties>'
            f'<Item class="ScreenGui" referent="H"><Properties>{text.format("Hud")}</Properties></Item></Item>'
            f'<Item class="ServerScriptService" referent="S"><Properties>{text.format("ServerScriptService")}</Properties>'
            f'<Item class="Script" referent="M"><Properties>{text.format("Start")}<ProtectedString name="Source">'
            'workspace:SetAttribute("N", (workspace:GetAttribute("N") or 0) + 1)</ProtectedString></Properties></Item>'
            '</Item></roblox>', encoding="utf-8")
        self.addCleanup(play_pool.close_idle, self.root)

    def play(self, picture=False, **options):
        request = {"file": str(self.place), "_binary": str(self.binary), "mode": "play", "user": "-2", "on": "server",
                   "seconds": 5, **options}
        captures = None
        if picture:
            captures = playtest.CaptureArea(self.root / ".studio-workflow" / "captures")
            request["capture_dir"] = str(captures.new_run())
        job = playtest.Job(request, workspace=self.root, captures=captures)
        if not job.wait(120):
            job.cancel()
            self.fail("the Play did not finish")
        self.assertIsNone(job.error)
        return job.result

    def processes(self):
        return [(worker.process.pid, worker.count) for worker in play_pool._workers]

    @staticmethod
    def told(report):
        # Files that this Studio lacks are told by the clock of the computer, sometimes after so short a Play.
        return {key: report.get(key) for key in ("ok", "summary", "steps", "stopped", "probe", "errors", "warnings",
                                                 "engine_gaps", "kicked", "failed_step")}

    def test_failures_keep_the_process_and_reach_no_later_play(self):
        clean = {"steps": [{"wait": 0.5}], "probe": self.PROBE}
        expected = self.play(**clean)
        self.assertTrue(expected["ok"], expected)
        self.assertEqual((expected["probe"]["value"]["n"], expected["probe"]["value"]["saved"]), (1, "none"))
        play_pool.close_idle(self.root)
        before = None
        for index, steps in enumerate(([{"run": self.MESS + 'error("boom")'}],
                                       [{"run": self.MESS}, {"wait": "false", "timeout": 0.2}],
                                       [{"run": self.MESS}, {"run": 'game.Players:GetPlayers()[1]:Kick("bye")'}, {"wait": 1}])):
            failed = self.play(steps=steps)
            self.assertFalse(failed["ok"], failed)
            self.assertNotIn("worker_retired", failed)
            (pid, count), = self.processes()
            self.assertEqual((pid, count), (before or pid, 2 * index + 1))
            before = pid
            after = self.play(**clean)
            self.assertTrue(after["place_cache_hit"])
            self.assertEqual(self.told(after), self.told(expected))

    def test_a_process_over_the_limit_ends_and_an_offline_check_keeps_its_own(self):
        with mock.patch.object(play_pool, "MAX_RESIDENT", 1 << 20), mock.patch.object(play_pool, "SETTLE_SECONDS", 0.05):
            self.assertNotIn("worker_retired", self.play(steps=[{"wait": 0.1}]), "the report leaves before the place")
            limit = time.monotonic() + 30
            while self.processes() and time.monotonic() < limit:
                time.sleep(0.05)
        self.assertFalse(self.processes())
        self.play(steps=[{"wait": 0.1}])
        check = {"mode": "check", "steps": [{"run": 'error("boom")'}]}
        for hit in (False, True):
            report = self.play(**check)
            self.assertEqual((report["ok"], report["place_cache_hit"], report.get("worker_retired")), (False, hit, None))
            self.assertNotIn("reused", report)
        self.assertEqual(sorted(count for _, count in self.processes()), [1, 2])

    @unittest.skipUnless(os.environ.get("SW_TEST_GPU") == "1", "set SW_TEST_GPU=1 on a machine with a GPU")
    def test_an_incomplete_picture_keeps_the_process_and_the_next_picture_is_the_same(self):
        shot = {"capture": {"from": [30, 30, 30], "at": [0, 0, 0]}}
        lost = ('local image = Instance.new("ImageLabel") image.Name = "Icon" image.Size = UDim2.fromOffset(200, 200)'
                ' image.Image = "rbxasset://textures/not-here.png" image.Parent = player.PlayerGui.Hud')

        def picture(report):
            return Path(report["visual"]["captures"][0]["path"]).read_bytes()

        clean = {"picture": True, "speed": 1, "steps": [{"wait": 1}, shot], "probe": self.PROBE}
        expected = self.play(**clean)
        play_pool.close_idle(self.root)
        failed = self.play(picture=True, speed=1, steps=[{"run": lost, "on": "client"}, {"run": self.MESS}, {"wait": 1}, shot])
        self.assertEqual((failed["ok"], failed["steps_ok"], failed["render_incomplete"]), (False, True, True))
        self.assertIn({"kind": "image", "asked": "rbxasset://textures/not-here.png",
                       "where": "Players.Player2.PlayerGui.Hud.Icon", "reason": "request failed"},
                      failed["assets_failed_no_id"])
        self.assertIn("None of them names an asset ID", failed["asset_note"])
        self.assertNotIn("worker_retired", failed)
        after = self.play(**clean)
        self.assertTrue(after["place_cache_hit"])
        # What this Studio lacks for the character is told by every Play, whatever an earlier one in the process met.
        for key in ("ok", "probe", "assets_failed", "assets_failed_no_id", "asset_note"):
            self.assertEqual(after.get(key), expected.get(key), key)
        self.assertNotIn("not-here", json.dumps(after))
        self.assertEqual(picture(after), picture(expected))
        self.assertNotEqual(picture(after), picture(failed))
