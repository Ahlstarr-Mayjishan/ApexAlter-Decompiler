"""Unit tests for scripts/potassium_live.py (no executor, no game, no network beyond loopback)."""
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import potassium_live as live  # noqa: E402


def script(live_id, rev, name="A", status="decompiled", **extra):
    record = {"liveId": live_id, "rev": rev, "index": live_id * 10 + rev, "name": name, "className": "ModuleScript",
              "robloxPath": f"ReplicatedStorage.{name}", "pathSegments": ["ReplicatedStorage", name], "status": status}
    record.update(extra)
    return record


class CompactTests(unittest.TestCase):
    def test_latest_rev_wins_and_order_is_deterministic(self):
        records = [script(2, 1, "B"), script(1, 1, "A", bytecodeHash="old"), script(1, 2, "A", bytecodeHash="new")]
        first = live.compact_scripts(records)
        self.assertEqual([r["name"] for r in first], ["A", "B"])
        self.assertEqual(first[0]["bytecodeHash"], "new")
        self.assertEqual([r["index"] for r in first], [1, 2])
        self.assertEqual(first, live.compact_scripts(list(reversed(records))))

    def test_remotes_deduplicated(self):
        remote = {"name": "R", "className": "RemoteEvent", "robloxPath": "ReplicatedStorage.R", "pathSegments": ["ReplicatedStorage", "R"]}
        self.assertEqual(len(live.compact_remotes([remote, dict(remote)])), 1)

    def test_torn_tail_line_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.jsonl"
            path.write_text(json.dumps(script(1, 1)) + "\n" + '{"liveId": 2, "rev"', encoding="utf-8")
            self.assertEqual(len(live.read_jsonl(path)), 1)

    def test_stage_skips_unflushed_source_and_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "live" / "sources").mkdir(parents=True)
            (root / "live" / "sources" / "h1.luau").write_text("return 1\n", encoding="utf-8")
            records = [script(1, 1, "A", sourceFile="sources/h1.luau"), script(2, 1, "B", sourceFile="sources/missing.luau"),
                       script(3, 1, "C", status="failed", error="x", bytecodeFile="../escape.bin")]
            (root / "live" / "manifest.partial.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
            kept, _ = live.stage_input(root / "live", root / "stage")
            self.assertEqual([r["name"] for r in kept], ["A", "C"])  # B has no source yet; retried next generation
            self.assertNotIn("bytecodeFile", kept[1])
            self.assertTrue((root / "stage" / "sources" / "h1.luau").is_file())


class WebSocketTests(unittest.TestCase):
    def test_flush_message_wakes_receiver(self):
        wake, stop, clients = threading.Event(), threading.Event(), []
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        live.serve_ws(port, wake, stop, lambda text: None, clients)
        try:
            conn = socket.create_connection(("127.0.0.1", port), timeout=3)
            conn.sendall(b"GET / HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
            response = conn.recv(4096)
            self.assertIn(b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=", response)  # RFC 6455 sample accept value
            payload = json.dumps({"t": "flush"}).encode()
            mask = b"\x01\x02\x03\x04"
            masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            conn.sendall(bytes([0x81, 0x80 | len(payload)]) + mask + masked)
            self.assertTrue(wake.wait(3))
            conn.close()
        finally:
            stop.set()


class FakeAgent:
    """Writes what Potassium Live.luau writes: manifest.json, partial manifest, live-status.json, follow.json."""

    def __init__(self, folder, place=1, session="aaaaaaaa-1111", with_session=True):
        self.folder, self.place, self.session, self.with_session = Path(folder), place, session, with_session
        self.count = 0
        self.start(session)

    def start(self, session):
        self.session, self.count = session, 0
        (self.folder / "sources").mkdir(parents=True, exist_ok=True)
        meta = {"live": True, "placeId": self.place}
        if self.with_session:
            meta["session"] = session
        (self.folder / "manifest.json").write_text(json.dumps(meta), encoding="utf-8")
        (self.folder / "manifest.partial.jsonl").write_text("", encoding="utf-8")
        (self.folder / "remotes.partial.jsonl").write_text("", encoding="utf-8")

    def stream(self, n):
        with open(self.folder / "manifest.partial.jsonl", "a", encoding="utf-8") as handle:
            for _ in range(n):
                self.count += 1
                name = f"S{self.count}"
                (self.folder / "sources" / f"{self.session}-{name}.luau").write_text("return 1\n", encoding="utf-8")
                handle.write(json.dumps(script(self.count, 1, name, sourceFile=f"sources/{self.session}-{name}.luau")) + "\n")

    def status(self, phase):
        doc = {"seq": 1, "scripts": self.count}
        if self.with_session:
            doc.update(session=self.session, placeId=self.place, phase=phase)
        (self.folder / "live-status.json").write_text(json.dumps(doc), encoding="utf-8")

    def follow(self, base, root):
        (Path(base) / "follow.json").write_text(json.dumps({"root": root, "session": self.session, "placeId": self.place}), encoding="utf-8")


class ReceiverStateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="liverx-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.base = self.root / "AHL Live" / "game"
        self.base.mkdir(parents=True)
        self.out = self.root / "out"
        self.out.mkdir()
        self.logs = []
        self.builds = []
        self.diffs = []
        self.original = live.run_exe
        self.addCleanup(lambda: setattr(live, "run_exe", self.original))
        self.now = 100.0

    def receiver(self, quiet=1.0, max_wait=15.0, **kw):
        def fake_exe(exe, args, log, capture=None):
            if args[0] == "--convert-native":
                Path(args[3]).mkdir(parents=True)
                self.builds.append(Path(args[2]))
            elif args[0] == "--diff" and capture is not None:
                self.diffs.append((args[1].name, args[2].name))
                live.write_atomic(capture, "REAL DIFF\n")
            return True

        live.run_exe = fake_exe
        return live.LiveReceiver(self.base, self.out, "exe", 5, quiet, max_wait, self.logs.append, **kw)

    def tick(self, rx, seconds=0.5):
        self.now += seconds
        return rx.step(self.now)

    def run_for(self, rx, seconds):
        results = []
        for _ in range(int(seconds / 0.5)):
            result = self.tick(rx)
            if result:
                results.append(result)
        return results

    def status_file(self):
        return json.loads((self.out / "live-status.json").read_text(encoding="utf-8"))

    def test_restart_skips_unpublished_conversion_for_diff(self):
        agent = FakeAgent(self.base)
        self.first_build(agent, self.receiver())
        (self.out / "gen-000002").mkdir()  # conversion interrupted before publishing status
        agent.stream(1)
        self.assertEqual(self.tick(self.receiver())["generation"], 3)
        self.assertEqual(self.diffs, [("gen-000001", "gen-000003")])

    def test_restart_without_valid_publication_never_guesses_baseline(self):
        agent = FakeAgent(self.base)
        self.first_build(agent, self.receiver())
        live.write_atomic(self.out / "live-status.json", '{"generation":1,"workspace":"../other"}')
        agent.stream(1)
        self.assertEqual(self.tick(self.receiver())["generation"], 2)
        self.assertEqual(self.diffs, [])

    def test_restart_distinguishes_sessions_with_matching_prefixes(self):
        agent = FakeAgent(self.base)
        self.first_build(agent, self.receiver())
        agent.start("aaaaaaaa-2222")
        agent.stream(2)
        agent.status("steady")
        status = self.tick(self.receiver())
        self.assertEqual(status["session"], "aaaaaaaa")
        self.assertNotIn(agent.session, json.dumps(status))
        self.assertEqual(status["reason"], "reset")
        self.assertEqual(self.diffs, [])

    def test_restart_reads_legacy_session_prefix(self):
        agent = FakeAgent(self.base)
        self.first_build(agent, self.receiver())
        status = self.status_file()
        status.pop("sessionDigest")
        live.write_atomic(self.out / "live-status.json", json.dumps(status))
        agent.stream(1)
        self.assertEqual(self.tick(self.receiver())["reason"], "update")
        self.assertEqual(self.diffs, [("gen-000001", "gen-000002")])

    def test_restart_across_sessions_suppresses_diff(self):
        agent = FakeAgent(self.base)
        self.first_build(agent, self.receiver())
        agent.start("bbbbbbbb-2222")
        agent.stream(2)
        agent.status("steady")
        status = self.tick(self.receiver())
        self.assertEqual(self.diffs, [])
        self.assertEqual(status["reason"], "reset")
        self.assertEqual(status["resets"], 1)

    def test_duplicate_input_skips_conversion(self):
        agent = FakeAgent(self.base)
        agent.stream(1)
        agent.status("steady")
        rx = self.receiver()
        self.assertEqual(self.tick(rx)["generation"], 1)
        journal = self.base / "manifest.partial.jsonl"
        journal.write_bytes(journal.read_bytes() * 2)
        self.assertEqual(self.run_for(rx, 3), [])
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.status_file()["generation"], 1)
        agent.stream(1)
        self.assertEqual(self.run_for(rx, 3)[0]["scripts"], 2)

    def test_late_metadata_rebuilds_without_journal_append(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx, scripts=1)
        meta = self.base / "manifest.json"
        doc = json.loads(meta.read_text(encoding="utf8"))
        doc["placeVersion"] = 42
        meta.write_text(json.dumps(doc), encoding="utf8")
        self.assertEqual([g["generation"] for g in self.run_for(rx, 4)], [2])
        self.assertEqual(live.read_json(self.out / "_stage/manifest.json")["placeVersion"], 42)
        prior = live.signature(self.base)
        meta.write_text(json.dumps(doc, indent=2), encoding="utf8")
        self.assertEqual(live.signature(self.base), prior)
        self.assertEqual(self.run_for(rx, 4), [])
        self.assertEqual(len(self.builds), 2)
        stamp = meta.stat().st_mtime_ns
        doc["placeVersion"] = 43
        meta.write_text(json.dumps(doc, indent=2), encoding="utf8")
        os.utime(meta, ns=(stamp, stamp))
        self.assertEqual([g["generation"] for g in self.run_for(rx, 4)], [3])

    def test_non_object_metadata_uses_same_fallback_as_identity(self):
        agent = FakeAgent(self.base)
        agent.stream(1)
        agent.status("steady")
        (self.base / "manifest.json").write_text("null", encoding="utf8")
        rx = self.receiver()
        self.assertEqual(self.tick(rx)["scripts"], 1)

    def test_same_size_replacement(self):
        agent = FakeAgent(self.base)
        agent.stream(1)
        agent.status("steady")
        rx = self.receiver()
        self.tick(rx)
        src = next((self.base / "sources").glob("*.luau"))
        src.write_bytes(src.read_bytes().replace(b"1", b"2"))
        journal = self.base / "manifest.partial.jsonl"
        journal.write_bytes(journal.read_bytes() * 2)
        self.assertEqual(self.run_for(rx, 3)[0]["generation"], 2)
        self.assertEqual((self.out / "_stage" / "sources" / src.name).read_bytes(), src.read_bytes())

    def test_same_length_manifest_rewrite_and_missing_generation(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx, scripts=1)
        journal = self.base / "manifest.partial.jsonl"
        stamp = journal.stat().st_mtime_ns
        journal.write_bytes(journal.read_bytes().replace(b'"rev": 1', b'"rev": 2'))
        os.utime(journal, ns=(stamp, stamp + 2_000_000_000))
        self.assertEqual(self.run_for(rx, 3)[0]["generation"], 2)
        previous = self.out / self.status_file()["workspace"]
        previous.rename(self.out / "unavailable")
        journal.write_bytes(journal.read_bytes() * 2)
        self.assertEqual(len(self.run_for(rx, 3)), 1)
        self.assertEqual(len(self.builds), 3)

    def test_duplicate_journal_with_new_evidence_is_not_discarded(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx, scripts=1)
        journal = self.base / "manifest.partial.jsonl"
        journal.write_bytes(journal.read_bytes() * 2)
        self.add_evidence(agent, 3)
        self.assertEqual(self.run_for(rx, 3)[0]["liveEvidence"], 1)

    def test_late_source_recovers_without_another_journal_append(self):
        agent = FakeAgent(self.base)
        agent.stream(2)
        agent.status("steady")
        src = next((self.base / "sources").glob("*.luau"))
        src.unlink()
        rx = self.receiver()
        self.assertEqual(self.tick(rx)["scripts"], 1)
        self.assertEqual(self.run_for(rx, 3), [])
        src.write_bytes(b"return 2")
        self.assertEqual([g["scripts"] for g in self.run_for(rx, 4)], [2])
        self.assertEqual(len(self.builds), 2)

    def test_no_build_before_steady(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        agent.status("initial")
        for _ in range(40):  # 20 s of streaming: beyond --max-wait 15 and --quiet 1
            agent.stream(5)
            self.assertIsNone(self.tick(rx))
        self.assertEqual(self.builds, [])
        self.run_for(rx, 5)  # data quiet, still initial
        self.assertEqual(self.builds, [])
        agent.status("steady")
        built = self.tick(rx)
        self.assertEqual(built["generation"], 1)
        self.assertEqual(built["scripts"], 200)
        self.assertEqual(built["resets"], 0)
        self.assertEqual(built["reason"], "update")
        self.assertEqual(built["session"], "aaaaaaaa")
        # steady-state updates still use the normal quiet/max-wait rule
        agent.stream(1)
        self.assertEqual(len(self.run_for(rx, 2)), 1)

    def test_reset_builds_once_with_suppressed_diff(self):
        agent = FakeAgent(self.base, place=42)
        rx = self.receiver()
        agent.stream(3)
        agent.status("steady")
        self.assertEqual(self.tick(rx)["generation"], 1)
        # server hop: new session, truncated files, restream
        agent.start("bbbbbbbb-2222")
        agent.status("initial")
        self.assertIsNone(self.tick(rx))
        self.assertTrue(any("agent reset: new session bbbbbbbb" in line for line in self.logs))
        for _ in range(40):
            agent.stream(4)
            self.assertIsNone(self.tick(rx))
        agent.status("steady")
        built = self.tick(rx)
        self.assertEqual(built["generation"], 2)
        self.assertEqual(built["scripts"], 160)
        self.assertEqual((built["resets"], built["reason"], built["session"], built["placeId"]), (1, "reset", "bbbbbbbb", 42))
        diff = (self.out / "live-diff.md").read_text(encoding="utf-8")
        self.assertEqual(diff, "New server session (reset); diff against the previous session suppressed. placeId: 42.\n")
        self.assertEqual(len(self.run_for(rx, 10)), 0)  # exactly one generation
        self.assertEqual(len(self.builds), 2)
        # next update: real diff against the post-reset generation, reason back to update
        agent.stream(1)
        later = self.run_for(rx, 3)
        self.assertEqual((later[0]["generation"], later[0]["reason"], later[0]["resets"]), (3, "update", 1))
        self.assertEqual((self.out / "live-diff.md").read_text(encoding="utf-8"), "REAL DIFF\n")
        self.assertNotIn("time", json.dumps(self.status_file()).lower())

    def test_old_agent_shrink_and_quiet_fallback(self):
        agent = FakeAgent(self.base, with_session=False)
        rx = self.receiver()
        for _ in range(10):
            agent.stream(5)
            self.assertIsNone(self.tick(rx))  # startup also waits for quiet, ignoring max-wait
        self.assertEqual(len(self.run_for(rx, 2)), 1)
        agent.stream(5)
        self.tick(rx)
        # agent restarted: file truncated then restreamed (smaller than before)
        agent.start("ignored")
        self.assertIsNone(self.tick(rx))
        self.assertTrue(any("manifest shrank" in line for line in self.logs))
        for _ in range(40):  # 20 s > max-wait while streaming; the reset wait must not build
            agent.stream(1)
            self.assertIsNone(self.tick(rx))
        built = self.run_for(rx, 2)
        self.assertEqual(len(built), 1)
        self.assertEqual((built[0]["resets"], built[0]["reason"]), (1, "reset"))
        self.assertIn("suppressed", (self.out / "live-diff.md").read_text(encoding="utf-8"))

    def test_hard_cap_without_phase(self):
        agent = FakeAgent(self.base, with_session=False)
        rx = self.receiver()
        built = None
        for _ in range(int((live.FALLBACK_CAP + 5) / 0.5)):
            agent.stream(1)
            built = self.tick(rx) or built
        self.assertIsNotNone(built)

    def test_restart_during_staging_publishes_nothing(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        agent.stream(3)
        agent.status("steady")
        original, fired = live.stage_input, []

        def racing(live_dir, stage, *args):
            if not fired:
                fired.append(1)  # agent restarts after the step read its identity, before staging
                agent.start("eeeeeeee-5555")
                agent.stream(2)
                agent.status("initial")
            return original(live_dir, stage, *args)

        live.stage_input = racing
        self.addCleanup(lambda: setattr(live, "stage_input", original))
        self.assertIsNone(self.tick(rx))
        self.assertEqual(self.builds, [])
        self.assertFalse((self.out / "live-status.json").exists())
        self.assertIsNone(self.tick(rx))  # reset detected, still initial
        self.assertTrue(any("new session eeeeeeee" in line for line in self.logs))
        agent.stream(3)
        agent.status("steady")
        built = self.tick(rx)
        self.assertEqual((built["generation"], built["scripts"], built["resets"], built["reason"]), (1, 5, 1, "reset"))
        self.assertEqual(len(self.run_for(rx, 5)), 0)
        self.assertEqual(len(self.builds), 1)

    def check_restart_during_command(self, command):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        diff = self.out / "live-diff.md"
        diff.write_bytes(b"previous diff")
        published = [diff, self.out / "live-status.json", self.out / "live-evidence-carry.json"]
        before = [path.read_bytes() for path in published]
        original = live.run_exe

        def racing(exe, args, log, capture=None):
            result = original(exe, args, log, capture)
            if args[0] == command:
                live.run_exe = original
                agent.start("eeeeeeee-5555")
                agent.stream(5)  # larger journal, only the session reveals the reset
                agent.status("initial")
            return result

        live.run_exe = racing
        agent.stream(1)
        self.assertEqual(self.run_for(rx, 3), [])
        self.assertEqual([path.read_bytes() for path in published], before)
        self.assertFalse((self.out / "gen-000002").exists())
        agent.status("steady")
        built = self.tick(rx)
        self.assertEqual((built["generation"], built["scripts"], built["reason"]), (2, 5, "reset"))

    def test_restart_during_conversion(self):
        self.check_restart_during_command("--convert-native")

    def test_restart_during_diff(self):
        self.check_restart_during_command("--diff")

    def test_append_during_conversion_is_published_next(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        original = live.run_exe

        def racing(exe, args, log, capture=None):
            live.run_exe = original
            agent.stream(1)
            return original(exe, args, log, capture)

        live.run_exe = racing
        self.assertEqual(self.first_build(agent, rx)["scripts"], 3)
        self.assertEqual([r["scripts"] for r in self.run_for(rx, 5)], [4])

    def test_follow_changes_during_conversion(self):
        agent = FakeAgent(self.base)
        agent.stream(3)
        agent.status("steady")
        other = FakeAgent(self.base.parent / "game-777", place=777, session="cccccccc-3333")
        other.stream(2)
        other.status("steady")
        rx = self.receiver()
        original = live.run_exe

        def racing(exe, args, log, capture=None):
            live.run_exe = original
            other.follow(self.base, "AHL Live/game-777")
            return original(exe, args, log, capture)

        live.run_exe = racing
        self.assertIsNone(self.tick(rx))
        self.assertFalse((self.out / "live-status.json").exists())
        built = self.tick(rx)
        self.assertEqual((built["generation"], built["placeId"], built["scripts"], built["reason"]), (1, 777, 2, "reset"))

    def fail_conversions(self, count):
        original = live.run_exe
        attempts = []

        def failing(exe, args, log, capture=None):
            if args[0] == "--convert-native":
                attempts.append(self.now)
                if len(attempts) <= count:
                    return False
            return original(exe, args, log, capture)

        live.run_exe = failing
        return attempts

    def test_transient_conversion_failure_retries_without_new_journal(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        attempts = self.fail_conversions(1)
        agent.stream(1)
        self.run_for(rx, 1.5)
        self.assertEqual(self.status_file()["generation"], 1)
        builds = self.run_for(rx, 8)
        self.assertEqual([(b["generation"], b["scripts"]) for b in builds], [(2, 4)])
        self.assertGreaterEqual(attempts[1] - attempts[0], 1)

    def test_permanent_failure_waits_for_new_input_after_second_attempt(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        attempts = self.fail_conversions(2)
        agent.stream(2)
        agent.status("steady")
        self.assertEqual(self.run_for(rx, 20), [])
        self.assertEqual(len(attempts), 2)
        self.add_evidence(agent, 1)
        self.assertEqual(self.run_for(rx, 10), [])
        self.assertEqual(len(attempts), 2)
        agent.stream(1)
        self.assertEqual([b["scripts"] for b in self.run_for(rx, 5)], [3])

    def test_once_reports_conversion_failure_immediately(self):
        agent = FakeAgent(self.base)
        rx = self.receiver(once=True)
        attempts = self.fail_conversions(1)
        agent.stream(2)
        self.assertIs(self.tick(rx), False)
        self.assertEqual(len(attempts), 1)

    def test_failed_diff_does_not_reuse_previous_generation_diff(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        agent.stream(1)
        self.assertEqual(self.run_for(rx, 3)[0]["generation"], 2)
        diff = self.out / "live-diff.md"
        self.assertEqual(diff.read_bytes().strip(), b"REAL DIFF")
        original = live.run_exe

        def fail_diff(exe, args, log, capture=None):
            if args[0] == "--diff":
                return False
            return original(exe, args, log, capture)

        live.run_exe = fail_diff
        agent.stream(1)
        self.assertEqual(self.run_for(rx, 3)[0]["generation"], 3)
        self.assertIn("Diff unavailable for gen-000003", diff.read_text(encoding="utf-8"))
        live.run_exe = original
        agent.stream(1)
        self.assertEqual(self.run_for(rx, 3)[0]["generation"], 4)
        self.assertEqual(diff.read_bytes().strip(), b"REAL DIFF")

    def test_follow_switch_and_rejections(self):
        agent = FakeAgent(self.base, place=1)
        agent.stream(2)
        agent.status("steady")
        agent.follow(self.base, "AHL Live/game")  # points to itself
        rx = self.receiver()
        self.assertEqual(self.tick(rx)["agentRoot"], str(self.base.resolve()))
        other = self.base.parent / "game-777"
        agent2 = FakeAgent(other, place=777, session="cccccccc-3333")
        agent2.stream(2)
        agent2.status("steady")
        # traversal / non-sibling / foreign names are rejected
        for bad in ("AHL Live/../outside", "../game-777", "AHL Live/other-777", "Elsewhere/game-777", "AHL Live/game-999",
                    str(self.root / "elsewhere" / "game-777"), 5, ""):
            (self.base / "follow.json").write_text(json.dumps({"root": bad}), encoding="utf-8")
            self.assertIsNone(self.tick(rx), bad)
            self.assertEqual(rx.live, self.base, bad)
        self.assertEqual(rx.resets, 0)
        agent2.follow(self.base, "AHL Live/game-777")
        built = self.tick(rx)
        self.assertEqual(rx.live, other)
        self.assertEqual(built["agentRoot"], str(other.resolve()))
        self.assertEqual((built["resets"], built["reason"], built["placeId"]), (1, "reset", 777))
        self.assertTrue(any("following game-777" in line for line in self.logs))
        self.assertEqual(self.status_file()["agentRoot"], str(other.resolve()))
        # back to the original place: follow.json points at the base again
        agent.start("dddddddd-4444")
        agent.stream(2)
        agent.status("steady")
        agent.follow(self.base, "AHL Live/game")
        back = self.tick(rx)
        self.assertEqual(rx.live, self.base)
        self.assertEqual((back["agentRoot"], back["resets"], back["reason"]), (str(self.base.resolve()), 2, "reset"))

    # ---- evidence overlay (Wave 16): evidence-only changes never rebuild ----
    def add_evidence(self, agent, count, types=("string",), path="ReplicatedStorage/Remotes/Action", direction="S->C"):
        line = {"kind": "argShape", "path": path, "className": "RemoteEvent", "direction": direction, "count": count,
                "arities": [len(types)], "types": list(types), "session": agent.session}
        with open(self.base / "evidence.partial.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")

    def overlay_file(self):
        return json.loads((self.out / "live-evidence.json").read_text(encoding="utf-8"))

    def first_build(self, agent, rx, scripts=3):
        agent.stream(scripts)
        agent.status("steady")
        built = self.tick(rx)
        self.assertEqual(built["generation"], 1)
        return built

    def test_evidence_only_writes_overlay_and_never_builds(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.assertEqual(len(self.builds), 1)
        self.assertEqual(self.status_file()["evidenceFolded"], 0)
        self.add_evidence(agent, 4)
        self.assertEqual(self.run_for(rx, 4), [])  # no generation result
        self.assertEqual(len(self.builds), 1)
        self.assertFalse(list(self.out.glob("gen-000002")))
        status = self.status_file()
        self.assertEqual((status["generation"], status["workspace"], status["evidenceRev"], status["liveEvidence"]), (1, "gen-000001", 1, 1))
        self.assertIsInstance(status["evidenceAt"], float)
        overlay = self.overlay_file()
        self.assertEqual((overlay["rev"], overlay["argShapes"][0]["count"]), (1, 4))

    def test_overlay_is_debounced(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_evidence(agent, 1)
        self.run_for(rx, 1)
        self.assertEqual(self.status_file()["evidenceRev"], 1)
        self.add_evidence(agent, 2)
        self.run_for(rx, 3)  # inside the 5 s window: nothing written yet
        self.assertEqual(self.status_file()["evidenceRev"], 1)
        self.run_for(rx, 3)
        status = self.status_file()
        self.assertEqual(status["evidenceRev"], 2)
        self.assertEqual(self.overlay_file()["argShapes"][0]["count"], 3)  # recomputed from the file, not accumulated
        self.assertEqual((rx.overlays, len(self.builds)), (2, 1))

    def debounced_receiver(self):
        return self.receiver(live.REBUILD_QUIET_S, live.REBUILD_MAX_WAIT_S)

    def test_burst_of_arrivals_inside_quiet_window_rebuilds_once(self):
        agent = FakeAgent(self.base)
        agent.status("steady")
        rx = self.debounced_receiver()
        agent.stream(1)
        self.assertEqual(self.tick(rx)["generation"], 1)
        for _ in range(10):  # 10 arrivals, 0.5 s apart: every gap is inside the 1 s quiet window
            agent.stream(1)
            self.assertIsNone(self.tick(rx))
        self.assertEqual(len(self.builds), 1)
        built = self.run_for(rx, 5)
        self.assertEqual([status["generation"] for status in built], [2])
        self.assertEqual(len(self.builds), 2)

    def test_continuous_arrivals_still_rebuild_by_max_wait_cap(self):
        agent = FakeAgent(self.base)
        agent.status("steady")
        rx = self.debounced_receiver()
        agent.stream(1)
        self.tick(rx)  # generation 1
        start, build_times = self.now, []
        for _ in range(int(40 / 0.5)):  # 40 s of arrivals every 0.5 s: never quiet for 1 s
            agent.stream(1)
            if self.tick(rx):
                build_times.append(self.now)
        self.assertGreaterEqual(len(build_times), 2)
        self.assertLessEqual(len(build_times), 3)  # capped, not one per arrival (80 arrivals)
        gaps = [later - earlier for earlier, later in zip([start] + build_times, build_times)]
        self.assertTrue(all(gap <= live.REBUILD_MAX_WAIT_S + 0.5 for gap in gaps), gaps)

    def test_single_arrival_rebuilds_after_quiet_window(self):
        agent = FakeAgent(self.base)
        agent.status("steady")
        rx = self.debounced_receiver()
        agent.stream(1)
        self.tick(rx)  # generation 1
        agent.stream(1)
        arrival = self.now + 0.5  # the tick that first sees the new line
        seen = []
        for _ in range(10):
            if self.tick(rx):
                seen.append(self.now)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0] - arrival, live.REBUILD_QUIET_S)

    def test_manifest_change_still_builds_and_does_not_double_count(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_evidence(agent, 4)
        self.run_for(rx, 2)
        self.assertEqual(self.overlay_file()["rev"], 1)
        agent.stream(1)
        built = self.run_for(rx, 3)
        self.assertEqual(len(built), 1)
        self.assertEqual(len(self.builds), 2)
        folded = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(folded["argShapes"][0]["count"], 4)  # the build's own snapshot: partial once, not carry + partial
        status = self.status_file()
        self.assertEqual((status["generation"], status["evidenceRev"], status["evidenceFolded"]), (2, 1, 1))
        # more evidence after the build: the overlay is carry (base) + the whole partial file, still 4 + 3
        self.add_evidence(agent, 3)
        self.run_for(rx, 2)
        self.assertEqual(self.overlay_file()["argShapes"][0]["count"], 7)
        self.assertEqual(self.overlay_file()["rev"], 2)
        agent.stream(1)  # next rebuild folds it exactly once
        self.run_for(rx, 3)
        self.assertEqual(json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))["argShapes"][0]["count"], 7)

    def test_new_session_same_place_keeps_old_evidence_once(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_evidence(agent, 4)
        self.run_for(rx, 2)
        agent.start("bbbbbbbb-2222")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        self.add_evidence(agent, 1, types=("number",))
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 3)
        self.assertEqual(len(self.builds), 2)
        folded = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))["argShapes"][0]
        self.assertEqual((folded["count"], folded["types"]), (5, ["number|string"]))
        self.add_evidence(agent, 2, types=("number",))
        self.run_for(rx, 7)
        merged = self.overlay_file()["argShapes"][0]
        self.assertEqual((merged["count"], merged["types"]), (7, ["number|string"]))  # 4 carried + 1 + 2, each once

    def test_follow_without_place_never_inherits_previous_evidence(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.add_evidence(agent, 4)
        self.first_build(agent, rx)
        other = FakeAgent(self.base.parent / "game-next", place=None, session="cccccccc-3333")
        other.stream(2)
        other.status("steady")
        other.follow(self.base, "AHL Live/game-next")
        built = self.tick(rx)
        self.assertNotIn("placeId", built)
        self.assertEqual(built["liveEvidence"], 0)
        other.place = 6
        other.status("steady")
        self.assertEqual([r["placeId"] for r in self.run_for(rx, 3)], [6])

    def test_stale_status_cannot_supply_new_session_place(self):
        agent = FakeAgent(self.base, place=5)
        agent.status("steady")
        agent.place = None
        agent.start("cccccccc-3333")
        self.assertEqual(live.agent_identity(self.base), (agent.session, None, "initial"))

    def test_place_change_alone_invalidates_generation(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        agent.place = 6
        agent.status("steady")
        (self.base / "manifest.json").write_text(json.dumps({"session": agent.session, "placeId": 6}), encoding="utf-8")
        builds = self.run_for(rx, 3)
        self.assertEqual([(b["placeId"], b["reason"]) for b in builds], [(6, "reset")])

    def test_place_change_drops_foreign_evidence(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_evidence(agent, 4)
        self.run_for(rx, 2)
        self.assertEqual(self.overlay_file()["placeId"], 5)
        agent.place = 6
        agent.start("cccccccc-3333")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 3)
        self.assertEqual(len(self.builds), 2)
        self.assertEqual(json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8")), {"argShapes": []})
        status = self.status_file()
        self.assertEqual((status["placeId"], status["evidenceFolded"]), (6, status["evidenceRev"]))
        self.add_evidence(agent, 2, types=("boolean",))
        self.run_for(rx, 2)
        overlay = self.overlay_file()
        self.assertEqual((overlay["placeId"], [(r["count"], r["types"]) for r in overlay["argShapes"]]), (6, [(2, ["boolean"])]))
        self.assertGreater(overlay["rev"], status["evidenceFolded"])

    # ---- listener state (Wave 17): same stream, same overlay path, never a rebuild ----
    def add_listener(self, agent, state, at, path="ReplicatedStorage/Remotes/Action", checks=1):
        line = {"kind": "listener", "path": path, "className": "RemoteEvent", "direction": "S->C", "state": state,
                "checks": checks, "at": at, "session": agent.session}
        with open(self.base / "evidence.partial.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")

    def test_listener_only_change_goes_through_overlay_not_rebuild(self):
        agent = FakeAgent(self.base)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_listener(agent, "no-listener", 1000)
        self.assertEqual(self.run_for(rx, 4), [])
        self.assertEqual(len(self.builds), 1)
        overlay = self.overlay_file()
        self.assertEqual(overlay["argShapes"], [])
        self.assertEqual([(r["path"], r["state"], r["checks"], r["at"]) for r in overlay["listenerState"]],
                         [("ReplicatedStorage/Remotes/Action", "no-listener", 1, 1000)])
        status = self.status_file()
        self.assertEqual((status["evidenceRev"], status["liveListeners"], status["generation"]), (1, 1, 1))
        self.add_listener(agent, "connected", 1010, checks=3)  # a state change later: still the overlay only
        self.run_for(rx, 7)
        self.assertEqual(len(self.builds), 1)
        self.assertEqual([r["state"] for r in self.overlay_file()["listenerState"]], ["connected"])  # latest wins
        self.assertEqual(self.overlay_file()["rev"], 2)

    def test_listener_carry_survives_rebuild_and_new_session(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_listener(agent, "connected", 1000)
        self.add_listener(agent, "released", 1005, path="ReplicatedStorage/Remotes/Other")
        self.add_evidence(agent, 2)
        self.run_for(rx, 2)
        agent.stream(1)  # manifest change: a rebuild folds the listener state into the snapshot, once
        self.run_for(rx, 3)
        self.assertEqual(len(self.builds), 2)
        snap = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["path"].rsplit("/", 1)[-1], r["state"]) for r in snap["listenerState"]], [("Action", "connected"), ("Other", "released")])
        self.assertEqual(self.status_file()["liveListeners"], 2)
        # new agent session, same place, empty stream: the carried states still show and a newer line replaces its own entry
        agent.start("bbbbbbbb-2222")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        self.add_listener(agent, "no-listener", 2000)
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 3)
        self.assertEqual(len(self.builds), 3)
        snap = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual([(r["path"].rsplit("/", 1)[-1], r["state"], r["at"]) for r in snap["listenerState"]], [("Action", "no-listener", 2000), ("Other", "released", 1005)])
        # another place: nothing is carried
        agent.place = 6
        agent.start("cccccccc-3333")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 3)
        self.assertEqual(json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8")), {"argShapes": []})

    # ---- passive outgoing timing (Wave 19): SUMMED, so the carry must not count a line twice ----
    def add_timing(self, agent, sends, gaps, min_gap=None, per_sec=1, starts=0, done=0, rtt=None, path="ReplicatedStorage/Remotes/Action"):
        line = {"kind": "timing", "path": path, "className": "RemoteEvent", "direction": "C->S", "sends": sends, "gaps": gaps,
                "maxPerSec": per_sec, "session": agent.session}
        if min_gap is not None:
            line["minGapMs"] = min_gap
        if starts:
            line.update(starts=starts, done=done, rtt=rtt or [0] * 16)
        with open(self.base / "evidence.partial.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line) + "\n")

    @staticmethod
    def hist(**at):
        out = [0] * 16
        for index, value in at.items():
            out[int(index[1:])] = value
        return out

    def test_timing_only_change_goes_through_overlay_and_sums_once_across_rebuild_and_sessions(self):
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_timing(agent, 5, self.hist(b0=3, b11=1), min_gap=0.4, per_sec=4)
        self.assertEqual(self.run_for(rx, 4), [])  # a timing-only change never rebuilds
        self.assertEqual(len(self.builds), 1)
        overlay = self.overlay_file()
        self.assertEqual((overlay["rev"], overlay["argShapes"]), (1, []))
        row = overlay["timing"][0]
        self.assertEqual((row["sends"], row["minGapMs"], row["maxPerSec"], sum(row["gaps"])), (5, 0.4, 4, 4))
        self.assertEqual(self.status_file()["liveTiming"], 1)
        # a second flush of the same session adds; the overlay is recomputed from the whole file, not accumulated
        self.add_timing(agent, 3, self.hist(b0=1, b11=1), min_gap=0.2, per_sec=2, starts=2, done=1, rtt=self.hist(b4=1))
        self.run_for(rx, 7)
        row = self.overlay_file()["timing"][0]
        self.assertEqual((row["sends"], row["minGapMs"], row["maxPerSec"], row["gaps"][0], row["gaps"][11], row["starts"], row["done"]), (8, 0.2, 4, 4, 2, 2, 1))
        self.assertEqual(len(self.builds), 1)
        # a manifest change rebuilds: the snapshot folds the partial once, then the overlay is carry (base) + the whole partial
        agent.stream(1)
        self.assertEqual(len(self.run_for(rx, 3)), 1)
        snap = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual(snap["timing"][0]["sends"], 8)
        self.add_timing(agent, 2, self.hist(b2=1), min_gap=9.0)
        self.run_for(rx, 7)
        self.assertEqual((self.overlay_file()["timing"][0]["sends"], self.overlay_file()["timing"][0]["minGapMs"]), (10, 0.2))
        agent.stream(1)
        self.run_for(rx, 3)
        self.assertEqual(json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))["timing"][0]["sends"], 10)  # folded once
        # a new session of the same place carries the total once and sums the new session on top
        agent.start("bbbbbbbb-2222")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        self.add_timing(agent, 4, self.hist(b5=3), min_gap=30.0, per_sec=6)
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 3)
        row = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))["timing"][0]
        self.assertEqual((row["sends"], row["minGapMs"], row["maxPerSec"], sum(row["gaps"])), (14, 0.2, 6, 10))
        self.add_timing(agent, 1, self.hist(), per_sec=1)
        self.run_for(rx, 7)
        self.assertEqual(self.overlay_file()["timing"][0]["sends"], 15)  # 10 carried + 4 + 1, each once
        # another place: nothing is carried
        agent.place = 6
        agent.start("cccccccc-3333")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        agent.stream(3)
        agent.status("steady")
        self.run_for(rx, 3)
        self.assertEqual(json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8")), {"argShapes": []})

    def totals(self):
        doc = self.overlay_file()
        timing = doc["timing"][0]["sends"] if doc.get("timing") else 0
        shapes = next((r["count"] for r in doc["argShapes"] if r["direction"] == "C->S"), 0)
        return timing, shapes

    def test_counts_are_idempotent_across_reread_receiver_restart_agent_restart_with_file_kept_and_rebuild(self):
        """The agent appends to the SAME evidence.partial.jsonl after a restart, so older sessions' lines are re-read: every session
        must be counted once, whatever mix of re-reads, restarts and rebuilds happens."""
        agent = FakeAgent(self.base, place=5)
        rx = self.receiver()
        self.first_build(agent, rx)
        self.add_timing(agent, 10, self.hist(b5=9), per_sec=3)
        self.add_evidence(agent, 10, direction="C->S")
        self.run_for(rx, 6)
        self.assertEqual(self.totals(), (10, 10))
        self.add_timing(agent, 5, self.hist(b5=4), per_sec=3)
        self.add_evidence(agent, 5, direction="C->S")
        self.run_for(rx, 6)
        self.assertEqual(self.totals(), (15, 15))  # same session, appended
        self.run_for(rx, 6)
        self.assertEqual(self.totals(), (15, 15))  # re-read of unchanged lines
        # agent restarts, file KEPT (the agent only creates it when missing): new session, old lines still in the file
        agent.start("bbbbbbbb-2222")
        self.add_timing(agent, 7, self.hist(b5=6), per_sec=5)
        self.add_evidence(agent, 7, direction="C->S")
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx, 4)  # a rebuild folds the snapshot
        snap = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual((snap["timing"][0]["sends"], snap["argShapes"][0]["count"]), (22, 22))
        # receiver restart: a fresh receiver over the same out/ folder
        rx2 = self.receiver()
        self.run_for(rx2, 8)
        self.add_timing(agent, 1, self.hist(), per_sec=1)
        self.add_evidence(agent, 1, direction="C->S")
        self.run_for(rx2, 8)
        self.assertEqual(self.totals(), (23, 23))
        # agent restarts again, file TRUNCATED: earlier sessions come from the carry, once
        agent.start("cccccccc-3333")
        (self.base / "evidence.partial.jsonl").write_text("", encoding="utf-8")
        self.add_timing(agent, 2, self.hist(b1=1), per_sec=2)
        self.add_evidence(agent, 2, direction="C->S")
        agent.stream(2)
        agent.status("steady")
        self.run_for(rx2, 8)
        agent.stream(1)  # one more rebuild
        self.run_for(rx2, 4)
        snap = json.loads((self.builds[-1] / "live-evidence.json").read_text(encoding="utf-8"))
        self.assertEqual((snap["timing"][0]["sends"], snap["argShapes"][0]["count"]), (25, 25))
        self.add_timing(agent, 1, self.hist(), per_sec=1)
        self.add_evidence(agent, 1, direction="C->S")
        self.run_for(rx2, 8)
        self.assertEqual(self.totals(), (26, 26))

    def test_sessions_folded_past_the_cap_are_never_counted_again(self):
        """45 agent sessions share one kept evidence file: the 32-session cap folds the oldest into `older`; their lines stay in the
        file and must not be recomputed as fresh sessions (re-read and rebuild give the same total)."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            livedir, out = Path(tmp) / "live", Path(tmp) / "out"
            livedir.mkdir()
            out.mkdir()
            (out / "live-status.json").write_text(json.dumps({"workspace": "w"}), encoding="utf-8")
            (livedir / "evidence.partial.jsonl").write_text("", encoding="utf-8")

            def append(sid):
                hist = [0] * 16
                lines = [{"kind": "timing", "path": "Game.R", "className": "RemoteEvent", "direction": "C->S", "sends": 1, "gaps": hist,
                          "maxPerSec": 1, "session": sid},
                         {"kind": "argShape", "path": "Game.R", "className": "RemoteEvent", "direction": "C->S", "count": 1, "arities": [1],
                          "types": ["number"], "session": sid}]
                with open(livedir / "evidence.partial.jsonl", "a", encoding="utf-8") as handle:
                    for line in lines:
                        handle.write(json.dumps(line) + "\n")

            def flush(sid):
                (livedir / "manifest.json").write_text(json.dumps({"session": sid, "placeId": 1}), encoding="utf-8")
                live.write_evidence_overlay(livedir, out, 1, sid)
                doc = json.loads((out / "live-evidence.json").read_text(encoding="utf-8"))
                return doc["timing"][0]["sends"], doc["argShapes"][0]["count"]

            for number in range(45):
                sid = f"S{number}"
                append(sid)
                self.assertEqual(flush(sid), (number + 1, number + 1))
            carry = json.loads((out / "live-evidence-carry.json").read_text(encoding="utf-8"))
            self.assertEqual(len(carry["timingBySession"]), 33)  # 32 sessions + "older"
            self.assertEqual(carry["timingFolded"], sorted(f"S{n}" for n in range(13)))
            self.assertEqual(flush("S44"), (45, 45))  # re-read
            stream = live.read_jsonl(livedir / "evidence.partial.jsonl")
            got = live.carry_totals(out, 1, "S44", stream)  # the rebuild path
            self.assertEqual((got[3][0]["sends"], got[1][0]["count"]), (45, 45))
            live.write_carry(out, 1, "S44", got[0], got[1], [], got[2], got[3], got[4])
            self.assertEqual(live.carry_totals(out, 1, "S44", stream)[3][0]["sends"], 45)  # and again after the carry was rewritten

    def test_legacy_carry_from_an_earlier_session_is_not_counted_twice(self):
        """A carry written before per-session totals (Wave 18 and older) by session A, read after the agent restarted as B and kept
        appending to the same evidence file: A's lines are recomputed from the stream, so only the carry's `base` may be added."""
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)

            def line(sid):
                return {"kind": "argShape", "path": "Game.R", "className": "RemoteEvent", "direction": "S->C", "count": 1, "arities": [1],
                        "types": ["string"], "session": sid}

            older = live.compact_evidence([line("Z")] * 4)  # from before session A, no longer in the stream
            stream_a = [line("A")] * 10
            carry = {"placeId": 1, "session": "A", "argShapes": live.compact_evidence(older + stream_a), "base": older}
            (out / "live-evidence-carry.json").write_text(json.dumps(carry), encoding="utf-8")
            stream = stream_a + [line("B")] * 5
            self.assertEqual(live.carry_totals(out, 1, "B", stream)[1][0]["count"], 19)  # 4 + 10 + 5, not 4 + 10 + 10 + 5
            # the writer session's lines are gone (file reset): the carried total is the only copy of them
            self.assertEqual(live.carry_totals(out, 1, "B", [line("B")] * 5)[1][0]["count"], 19)
            # same session as the writer: unchanged rule
            self.assertEqual(live.carry_totals(out, 1, "A", stream_a)[1][0]["count"], 14)

    def test_compact_timing_rules(self):
        base = {"kind": "timing", "direction": "C->S", "className": "RemoteEvent", "path": "A/B"}
        rows = live.compact_timing([
            dict(base, sends=3, minGapMs=5.5, gaps=self.hist(b3=2), maxPerSec=2, starts=2, done=1, rtt=self.hist(b6=1)),
            dict(base, sends=2, minGapMs=2.25, gaps=self.hist(b3=1, b15=1), maxPerSec=5),
            dict(base, sends=0, gaps=self.hist(b1=9)),  # no sends: ignored
            dict(base, path="", sends=4, gaps=self.hist()),  # no path
            dict(base, direction="S->C", sends=4, gaps=self.hist()),
            dict(base, path="A/C", sends=1, gaps=[7, "x", -3, True] + [0] * 20),  # junk entries read as 0, extra buckets cut
            {"kind": "argShape", "path": "A/B", "direction": "C->S", "count": 9},
        ])
        self.assertEqual([r["path"] for r in rows], ["A/B", "A/C"])
        first = rows[0]
        self.assertEqual((first["sends"], first["minGapMs"], first["maxPerSec"], first["starts"], first["done"]), (5, 2.25, 5, 2, 1))
        self.assertEqual((first["gaps"][3], first["gaps"][15], first["rtt"][6], len(first["gaps"])), (3, 1, 1, 16))
        self.assertEqual(rows[1]["gaps"], [7] + [0] * 15)
        self.assertNotIn("minGapMs", rows[1])
        self.assertEqual(rows, live.compact_timing(rows))  # idempotent for one list
        self.assertEqual(rows, live.compact_timing(list(reversed(rows))))
        many = [dict(base, path=f"R/{i:03d}", sends=i + 1, gaps=self.hist()) for i in range(450)]
        kept = live.compact_timing(many)
        self.assertEqual((len(kept), kept[0]["path"], kept[-1]["path"]), (400, "R/050", "R/449"))  # busiest 400, sorted by path

    def test_compact_listeners_rules(self):
        base = {"kind": "listener", "direction": "S->C", "className": "RemoteEvent"}
        rows = live.compact_listeners([
            dict(base, path="A/B", state="no-listener", at=10, checks=2),
            dict(base, path="A/B", state="connected", at=20, checks=5),
            dict(base, path="A/B", state="released", at=15, checks=9),  # older than the latest: ignored
            dict(base, path="A/C", state="connected", at=5, checks=1),
            dict(base, path="A/C", state="released", at=5, checks=2),  # same second: the later line wins
            dict(base, path="A/D", state="weird", at=1), dict(base, path="", state="connected", at=1),
            dict(base, path="A/E", state="connected", at=1, direction="C->S"),
            {"kind": "argShape", "path": "A/F", "direction": "S->C", "count": 3, "types": ["string"]},
        ])
        self.assertEqual([(r["path"], r["state"], r["checks"]) for r in rows], [("A/B", "connected", 5), ("A/C", "released", 2)])
        self.assertEqual(rows, live.compact_listeners(rows))  # idempotent
        # listener lines never leak into the shape compaction
        self.assertEqual(live.compact_evidence([dict(base, path="A/B", state="connected", count=9)]), [])


if __name__ == "__main__":
    unittest.main()
