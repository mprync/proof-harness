"""Public CLI regressions for the trial deadline while the host is doing CPU work."""
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve()
BIN = Path(os.environ.get("PROOF_HARNESS_BIN", HERE.parents[2] / "target/release/proof-harness"))
HEADER = struct.Struct("<4sIIIQ")


def echo(mode):
    src, dst = sys.stdin.buffer, sys.stdout.buffer
    large = 0
    while header := src.read(HEADER.size):
        magic, count, ni, no, _ = HEADER.unpack(header)
        if (magic, ni, no) != (b"RFI1", 1, 1):
            raise ValueError("unexpected worker request")
        data = src.read(16 * count)
        if len(data) != 16 * count:
            raise EOFError("truncated request")
        reply = bytearray(b"RFO1" + header[4:] + data)
        if count > 1:
            large += 1
            if mode == "bad_next" and large == 2:
                reply[16] ^= 1
        dst.write(reply)
        dst.flush()
        if count > 1:
            print(count, file=sys.stderr, flush=True)


class Deadline(unittest.TestCase):
    def test_expired_generation_stops_before_pipe_io(self):
        # A wide frame consumes the tiny budget while the host prepares inputs.
        with tempfile.TemporaryDirectory() as folder:
            flow = Path(folder) / "wide.rf"
            inputs = "".join(f"in x{i} 0..100\n" for i in range(64))
            flow.write_text(f"flow wide\n{inputs}out first = x0\n")
            proc = subprocess.run(
                [BIN, "run", flow, "--count", "65536", "--batch", "65536",
                 "--timeout-ms", "1", "--", sys.executable, "-c",
                 "import sys; sys.stdin.buffer.read()"],
                text=True, capture_output=True, timeout=5,
            )
        self.assertEqual(proc.returncode, 2, (proc.stdout, proc.stderr))
        self.assertEqual(json.loads(proc.stdout), {"status": "error", "reason": "worker timeout"})

    def test_large_frames_keep_both_complete_traces(self):
        # A 24-byte row straddles the first 1 MiB boundary.
        with tempfile.TemporaryDirectory() as folder:
            flow = Path(folder) / "trace.rf"
            flow.write_text("flow trace\nin a 3..3\nin b 2..2\nout sum=a+b\nout diff=a-b\n")
            proc = subprocess.run(
                [BIN, "run", flow, "--count", "65536", "--batch", "65536",
                 "--", sys.executable, HERE.with_name("echo.py")],
                text=True, capture_output=True, timeout=8,
            )
        self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
        report = json.loads(proc.stdout)
        self.assertEqual((report["status"], report["executed"]), ("pass", 65_536))
        inputs, outputs = hashlib.sha256(), hashlib.sha256()
        for index in range(65_536):
            inputs.update(struct.pack("<Qqq", index, 3, 2))
            outputs.update(struct.pack("<Qqq", index, 5, 1))
        self.assertEqual(report["inputs"], inputs.hexdigest())
        self.assertEqual(report["observations"], outputs.hexdigest())

    def test_slow_vm_stops_inside_a_frame_and_retires_the_worker(self):
        # Warm up first so compilation and worker startup are outside the slow trial.
        # A complete response is cheap to echo but costly to verify in full.
        with tempfile.TemporaryDirectory() as folder:
            flow = Path(folder) / "slow.rf"
            slow = "x" + "+0" * 200_000
            for batch, frames, mode in [
                (65_536, 1, "serial"),
                (16_384, 2, "overlap"),
                (16_384, 2, "bad_next"),
                (16_384, 2, "last"),
            ]:
                with self.subTest(mode=mode):
                    expression, cases = slow, ""
                    if mode == "last":
                        # Leave the expensive arm for the last frame, while the producer joins.
                        expression = f"if(x,{slow},x)"
                        cases = "case 0\n" * batch + "case 1\n" * batch
                    flow.write_text(f"flow slow\nin x 0..1\nout copy = {expression}\n{cases}")
                    requests = [
                        {"op": "run", "count": 1},
                        {"op": "run", "count": batch * frames, "batch": batch, "final": True},
                        {"op": "run", "count": 1, "final": True},
                    ]
                    proc = subprocess.run(
                        [BIN, "serve", flow, "--timeout-ms", "1800",
                         "--", sys.executable, HERE, "--echo", mode],
                        input="".join(json.dumps(r) + "\n" for r in requests),
                        text=True, capture_output=True, timeout=30,
                    )
                    self.assertEqual(proc.returncode, 0, (proc.stdout, proc.stderr))
                    warm, expired, fresh = map(json.loads, proc.stdout.splitlines())
                    self.assertEqual(warm["status"], "pass", warm)
                    self.assertEqual(proc.stderr.splitlines(), [str(batch)] * frames)
                    self.assertEqual(
                        expired, {"status": "error", "reason": "worker timeout", "final": False}
                    )
                    self.assertEqual((fresh["status"], fresh["final"]), ("pass", True))
                    self.assertNotEqual(fresh["pid"], warm["pid"])


if __name__ == "__main__":
    if sys.argv[1:2] == ["--echo"]:
        echo(sys.argv[2])
    else:
        unittest.main()
