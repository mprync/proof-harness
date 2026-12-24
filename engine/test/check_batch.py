"""Public CLI contract for an explicitly shared, one-shot worker."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[1] / "target/release/proof-harness"))
ECHO = HERE / "echo.py"
SOURCE = "flow pairs\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\n"
ITEM = {"source": SOURCE + "case 10 3\n", "count": 8, "seed": 42}


class Batch(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def invoke(self, data, code=0, *, mode="clean", script=ECHO, watch=(), timeout=3000, pipeline=False):
        command = [BIN, "batch", "--timeout-ms", str(timeout)]
        if pipeline:
            command.append("--pipeline")
        for path in watch:
            command += ["--watch", path]
        if script is not None:
            command += ["--", sys.executable, script, mode]
        body = data if isinstance(data, bytes) else json.dumps(data).encode()
        p = subprocess.run(command, input=body, capture_output=True, timeout=20)
        self.assertEqual(p.returncode, code, (p.stdout[:500], p.stderr))
        self.assertEqual(len(p.stdout.splitlines()), 1, p.stdout[:500])
        result = json.loads(p.stdout)
        if code == 2:
            self.assertEqual(result["status"], "error", result)
            self.assertTrue(result["reason"])
            self.assertNotIn("reports", result)
            self.assertFalse(result.get("final", False))
        else:
            self.assertEqual(set(result), {"status", "final", "reports"})
            self.assertEqual(result["status"], "pass" if code == 0 else "fail")
            self.assertIs(result["final"], True)
            for report in result["reports"]:
                self.assertIs(report["final"], True)
        return result

    def test_one_fresh_worker_and_ordered_single_run_equivalence(self):
        items = [
            dict(ITEM, count=513, seed=2**64 - 1),
            dict(ITEM, source=SOURCE.replace("pairs", "next") + "# £\ncase 3 -1\n",
                 count=19, seed=0),
            dict(ITEM, count=1),
        ]
        reports = self.invoke(items)["reports"]
        self.assertEqual(len(reports), len(items))
        self.assertEqual(len({r["pid"] for r in reports}), 1)
        self.assertEqual(len({r["worker"] for r in reports}), 1)
        for item, report in zip(items, reports):
            path = self.folder / "source.rf"
            path.write_bytes(item["source"].encode())
            p = subprocess.run([BIN, "run", path, "--count", str(item["count"]),
                                "--seed", str(item["seed"]), "--", sys.executable, ECHO, "clean"],
                               capture_output=True, timeout=8, check=True)
            self.assertEqual(report["contract"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertEqual(report, {**json.loads(p.stdout), "final": True, "pid": report["pid"]})
        fresh = self.invoke([ITEM])["reports"]
        self.assertEqual(len(fresh), 1)
        self.assertNotEqual(fresh[0]["pid"], reports[0]["pid"])

    def test_mismatch_keeps_every_result_and_restarts_row_numbers(self):
        ok = dict(ITEM, count=1)
        bad = dict(ok, source=ok["source"].replace("a-b", "b-a"))
        reports = self.invoke([ok, bad, ok], 1)["reports"]
        self.assertEqual([r["status"] for r in reports], ["pass", "fail", "pass"])
        self.assertEqual(reports[1]["first"]["index"], 0)
        self.assertEqual(reports[1]["first"]["input"], [10, 3])
        self.assertEqual(reports[1]["first"]["field"], "diff")
        self.assertEqual(reports[1]["first"]["expected"], [13, -7])
        self.assertEqual(reports[1]["first"]["actual"], [13, 7])
        self.assertEqual(reports[0], reports[2])

    def test_strict_json_and_fixed_worker_authority(self):
        raw = json.dumps(ITEM).encode()
        for invalid in (b"", b"null", ITEM, [], b"[" + raw + b"] []", b"[", b"[\xff]",
                        b"[" + raw[:-1] + b', "seed": 999}]', [[SOURCE, 8, 42]]):
            with self.subTest(invalid=str(invalid)[:60]):
                self.invoke(invalid, 2)
        for bad in (None, {}, {"source": SOURCE, "count": 1}, dict(ITEM, source=1),
                    dict(ITEM, seed=-1), dict(ITEM, seed=2**64), dict(ITEM, seed=True),
                    dict(ITEM, count=False), dict(ITEM, count=1.5), dict(ITEM, count=0),
                    dict(ITEM, count=100_000_001), dict(ITEM, worker=["ignored"]),
                    dict(ITEM, watch=["ignored"]), dict(ITEM, offset=1), dict(ITEM, final=True),
                    dict(ITEM, group="same"), dict(ITEM, batch=1), dict(ITEM, cwd=".")):
            with self.subTest(item=bad):
                error = self.invoke([ITEM, bad], 2)
                self.assertIn("item 1", error["reason"])
        self.invoke([ITEM], 2, script=None)

    def test_preflight_rejects_paths_uncovered_pins_and_mixed_shapes(self):
        path = self.folder / "valid.rf"
        path.write_text(SOURCE)
        marker = self.folder / "started"
        script = self.folder / "probe.py"
        script.write_text(f"open({str(marker)!r}, 'w').close()\n" + ECHO.read_text())
        for source in (str(path), "broken", SOURCE + "case 1 2\ncase 1 2\n",
                       SOURCE + "sweep 10 0\n", SOURCE.replace("out diff=a-b\n", ""),
                       "flow other\nin a 0..5\nout sum=a\nout diff=a\n"):
            with self.subTest(source=source):
                bad = dict(ITEM, source=source, count=1)
                error = self.invoke([ITEM, bad], 2, script=script)
                self.assertIn("item 1", error["reason"])
                self.assertFalse(marker.exists())
        covered = dict(ITEM, source=SOURCE + "case 1 2\ncase 1 2\n", count=2)
        self.invoke([covered])

    def test_limits_include_the_last_item_and_all_stdin_bytes(self):
        item = dict(ITEM, count=1)
        self.invoke([item] * 4097, 2)
        self.invoke([dict(item, source=SOURCE + "#" + "x" * (1 << 20))], 2)
        reports = self.invoke([item] * 4096)["reports"]
        self.assertEqual(len(reports), 4096)
        self.assertEqual(len({r["pid"] for r in reports}), 1)
        body = json.dumps([item]).encode().ljust(16 * 1024 * 1024)
        self.invoke(body)
        self.invoke(body + b" ", 2)

    def test_late_evaluation_protocol_and_exit_errors_discard_all_reports(self):
        broken = dict(ITEM, source=SOURCE.replace("a-b", "a/b") + "case 2 0\n", count=1)
        error = self.invoke([ITEM, broken], 2, mode="wrong")
        self.assertIn("item 1", error["reason"])
        for mode in ("key", "sequence", "short", "tail", "hang", "crash"):
            with self.subTest(mode=mode):
                items = [ITEM, ITEM] if mode == "crash" else [ITEM]
                error = self.invoke(items, 2, mode=mode, timeout=500 if mode == "hang" else 3000)
                self.assertIn(f"item {len(items)-1}", error["reason"])

    def test_last_barrier_is_required_even_after_a_mismatch(self):
        script = self.folder / "barriers.py"
        trace = self.folder / "frames"
        fixture = ECHO.read_text()
        point = '    out = bytearray(b"RFO1"+header[4:])\n'
        self.assertEqual(fixture.count(point), 1)
        probe = (f"    with open({str(trace)!r}, 'a') as f:\n"
                 "        print(seq, count, file=f)\n"
                 "    if not count and seq == 4:\n"
                 "        out[16] ^= 1\n")
        script.write_text(fixture.replace(point, point + probe))
        error = self.invoke([ITEM, ITEM], 2, mode="wrong", script=script)
        self.assertIn("item 1", error["reason"])
        self.assertEqual(trace.read_text().splitlines(), ["1 8", "2 0", "3 8", "4 0"])

    def test_file_change_during_shutdown_invalidates_the_whole_group(self):
        first = self.folder / "first"
        second = self.folder / "second"
        first.write_text("stable")
        second.write_text("original")
        script = self.folder / "worker.py"
        script.write_text(ECHO.read_text() + f"\nwith open({str(second)!r}, 'w') as f:\n"
                          "    f.write('changed at EOF')\n")
        error = self.invoke([ITEM, ITEM], 2, script=script, watch=[first, second])
        self.assertIn("item 1", error["reason"])
        self.assertIn("changed", error["reason"])

    def test_pipelined_exhaustive_groups_preserve_every_frame_and_report(self):
        items = [dict(source=f"flow f{i}\nin a {i}..{i+1}\nin b 1..1\nout sum=a+b\nout diff=a-b\n",
                      count=2, seed=0, exhaustive=True) for i in range(127)]
        expected = self.invoke(items, 1, mode="wrong")["reports"]
        actual = self.invoke(items, 1, mode="wrong", pipeline=True)["reports"]
        self.assertEqual(len(set(r["pid"] for r in actual)), 1)
        for reports in (expected, actual):
            self.assertGreaterEqual(sum(r["executed"] + r.get("repeated", 0) for r in reports), 1000)
            self.assertEqual({"repeated" in r for r in reports if r["status"] == "pass"}, {True})
        # The rule that reaches the calls of the shared process depends on how many were sent together.
        same = dict(pid=0, repeated=0)
        self.assertEqual([r | same for r in actual], [r | same for r in expected])
        # Read the first two complete requests before answering either: two rows, five repeats and the barrier.
        few = [dict(item, calls=14) for item in items[:2]]
        worker = self.folder / "pipelined.py"
        source = ECHO.read_text().replace("while header :=",
            "import io\ncin = io.BytesIO(cin.read(2 * (24 + 24*2 + 24 + 24*5 + 24)))\nwhile header :=")
        worker.write_text(source)
        self.invoke(few, script=worker, pipeline=True)
        worker.write_text(source.replace("if mode==\"sequence\":", "if seq == 6:"))
        error = self.invoke(few, 2, script=worker, pipeline=True)
        self.assertIn("item 1", error["reason"])
        self.assertIn("sequence", error["reason"])
        for mode in ("key", "short", "tail", "crash", "hang"):
            with self.subTest(mode=mode):
                self.invoke(items[:2], 2, mode=mode, pipeline=True, timeout=500 if mode == "hang" else 3000)
        for serial in ([items[0], ITEM], [dict(items[0], count=2000, source=items[0]["source"].replace(
                "0..1", "0..1999"))]):
            self.invoke(serial, pipeline=True)

    def test_pipelined_deadline_applies_to_each_contract_including_its_barrier(self):
        item = dict(source="flow f\nin a 1..1\nin b 1..1\nout sum=a+b\nout diff=a-b\n",
                    count=1, seed=0, exhaustive=True, calls=3)
        slow = self.folder / "slow.py"
        source = ECHO.read_text().replace("    data = cin.read", "    if count: time.sleep(0.08)\n    data = cin.read")
        slow.write_text(source)
        self.invoke([item]*5, script=slow, pipeline=True, timeout=500)
        slow.write_text(source.replace("    if count:", "    if seq == 6: time.sleep(1)\n    if count:"))
        error = self.invoke([item]*5, 2, script=slow, pipeline=True, timeout=500)
        self.assertIn("item 1", error["reason"])


if __name__ == "__main__":
    unittest.main()
