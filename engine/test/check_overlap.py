"""CLI checks for bounded, ordered verification. The same file serves as a test worker."""
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import time
import unittest

HERE = Path(__file__).resolve()
BIN = HERE.parents[2] / "target/release/proof-harness"
FLOW = "flow pairs\nin a -20..20\nin b -5..5\nout sum=a+b\nout diff=a-b\n"
HEADER = struct.Struct("<4sIIIQ")
ROW = struct.Struct("<Qqq")
PREFIX = 16_384
COUNT = PREFIX + 13
SERIAL, OVERLAP = 64, 512


def worker(mode):
    src, dst = sys.stdin.buffer, sys.stdout.buffer
    inputs, observations = hashlib.sha256(), hashlib.sha256()
    seen = seq = 0
    while header := src.read(HEADER.size):
        magic, count, ni, no, sequence = HEADER.unpack(header)
        seq += 1
        if (magic, ni, no, sequence) != (b"RFI1", 2, 2, seq):
            raise ValueError("bad request header")
        data = src.read(count * ROW.size)
        if len(data) != count * ROW.size:
            raise EOFError("incomplete request")
        reply = bytearray(b"RFO1" + header[4:])
        for i, (key, a, b) in enumerate(ROW.iter_unpack(data), seen):
            bad_sum = mode == "wrong" and i in (512, COUNT - 1)
            bad_diff = mode == "wrong" and i in (511, 512)
            reply.extend(ROW.pack(key, a + b + bad_sum, a - b + bad_diff))

        end = seen + count
        if not count:
            if mode == "barrier" and seen == COUNT:
                reply[16] ^= 1
            if mode in ("clean", "wrong"):
                evidence = [seen, inputs.hexdigest(), observations.hexdigest()]
                print(json.dumps(evidence), file=sys.stderr, flush=True)
            seen = 0
            inputs, observations = hashlib.sha256(), hashlib.sha256()
        else:
            if mode == "first_header" and not seen and count >= SERIAL:
                reply[0] ^= 1
            if mode == "probe":
                if not seen:
                    reply[HEADER.size] ^= 1
                else:
                    print("lookahead", file=sys.stderr, flush=True)
            if mode == "competing" and end == PREFIX:
                reply[-ROW.size] ^= 1
            if end == COUNT:
                if mode == "last_id":
                    reply[-ROW.size] ^= 1
                elif mode in ("sequence", "competing"):
                    reply[16] ^= 1
                elif mode == "truncated":
                    dst.write(reply[:-1])
                    dst.flush()
                    return
                elif mode == "stall":
                    time.sleep(5)
            inputs.update(data)
            observations.update(reply[HEADER.size:])
            seen = end
        dst.write(reply)
        dst.flush()


def request(batch, count=COUNT, offset=0):
    return dict(op="run", batch=batch, count=count, offset=offset, seed=73)


class Overlap(unittest.TestCase):
    def serve(self, mode, requests, flow=FLOW):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pairs.rf"
            path.write_text(flow)
            timeout = "1000" if mode == "stall" else "5000"
            proc = subprocess.run(
                [BIN, "serve", path, "--timeout-ms", timeout, "--",
                 sys.executable, HERE, "--worker", mode],
                input="".join(json.dumps(r) + "\n" for r in requests),
                text=True, capture_output=True, timeout=15,
            )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        results = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual(len(results), len(requests), (proc.stdout, proc.stderr))
        return results, proc.stderr.splitlines()

    def test_ordered_evidence_and_worker_reuse(self):
        for mode, count in [("clean", PREFIX), ("wrong", COUNT)]:
            with self.subTest(mode=mode):
                offset = (1 << 64) - 1 - count
                requests = [request(b, count, offset) for b in (SERIAL, OVERLAP, SERIAL)]
                reports, trace = self.serve(mode, requests)
                self.assertEqual(len(trace), len(reports))
                for req, report, line in zip(requests, reports, trace):
                    expected = dict(batch=req["batch"], count=count, offset=offset, seed=73, input=None)
                    self.assertEqual(report["request"], expected)
                    self.assertEqual(report["executed"], count)
                    self.assertEqual(report["checks"], count * 2)
                    digests = [count, report["inputs"], report["observations"]]
                    self.assertEqual(json.loads(line), digests)
                    self.assertEqual(report, {**reports[0], "request": expected})
                report = reports[0]
                if mode == "clean":
                    self.assertEqual((report["status"], report["failed"]), ("pass", 0))
                    self.assertIsNone(report["first"])
                else:
                    self.assertEqual((report["status"], report["failed"]), ("fail", 3))
                    a, b = report["first"]["input"]
                    self.assertEqual(report["first"], dict(
                        index=offset + 511, field="diff", input=[a, b],
                        expected=[a + b, a - b], actual=[a + b, a - b + 1],
                    ))

    def test_only_one_frame_ahead_and_only_for_large_runs(self):
        # An invalid first ID makes the number of additional exchanges observable.
        for batch, count, ahead in [
            (512, 2047, 0), (512, 2048, 1), (512, 4096, 1),
            (64, COUNT, 0), (32768, 65536, 0), (512, COUNT, 1),
        ]:
            with self.subTest(batch=batch, count=count):
                (result,), trace = self.serve("probe", [request(batch, count)])
                self.assertEqual(result, {
                    "status": "error", "reason": "wrong row ID at index 0", "final": False,
                })
                self.assertEqual(trace, ["lookahead"] * ahead)

    def test_protocol_errors_and_recovery(self):
        shape = "worker reply shape, sequence or magic mismatch"
        for mode, reason in [
            ("first_header", shape),
            ("last_id", f"wrong row ID at index {COUNT - 1}"),
            ("competing", f"wrong row ID at index {PREFIX - 1}"),
            ("sequence", shape), ("barrier", shape),
            ("truncated", "worker read or deadline:"), ("stall", "worker read or deadline:"),
        ]:
            with self.subTest(mode=mode):
                results, _ = self.serve(mode, [request(SERIAL), request(OVERLAP), request(512, 37)])
                for error in results[:2]:
                    self.assertEqual(error["status"], "error")
                    self.assertTrue(error["reason"].startswith(reason), error)
                self.assertEqual(results[-1]["status"], "pass")

    def test_vm_error_beats_a_later_exchange_error_and_survives_final_join(self):
        flow = "flow guarded\nin a 0..1\nin b 0..1\nout sum=if(b,a+b,1/b)\nout diff=a-b\n"
        for index, mode in [(PREFIX - 1, "sequence"), (COUNT - 1, "normal")]:
            with self.subTest(index=index):
                source = flow + "case 1 1\n" * index + "case 1 0\n"
                requests = [request(SERIAL), request(OVERLAP), request(512, 1)]
                results, _ = self.serve(mode, requests, source)
                expected = f"case {index}: line 4: invalid or overflowing Div (1, 0)"
                self.assertEqual(
                    results[:2], [dict(status="error", reason=expected, final=False)] * 2
                )
                self.assertEqual(results[-1]["status"], "pass")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        worker(sys.argv[2])
    else:
        unittest.main()
