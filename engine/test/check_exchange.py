"""An external runner owns the app. The harness owns every input and verdict."""
from contextlib import suppress
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from check_exhaustive import BIN, RULE, traces


class Exchange(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.rule = self.root / "pair.rf"
        self.rule.write_text(RULE)
        self.digest = hashlib.sha256(self.rule.read_bytes()).hexdigest()

    def execute(self, change=None, *, batch=32, expect=0):
        cmd = [BIN, "exchange", self.rule, "--batch", str(batch), "--timeout-ms", "2000"]
        seen = []
        with subprocess.Popen(cmd, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as proc:
            try:
                for line in proc.stdout:
                    query = json.loads(line)
                    if query.get("op") != "cases":
                        break
                    rows, first = query["rows"], len(seen) < 90
                    self.assertEqual(set(query), {"op", "contract", "last", "rows"})
                    self.assertEqual(query["contract"], self.digest)
                    left = 90 - len(seen) if first else 1000 - len(seen)
                    self.assertEqual(len(rows), 0 if expect == 1 and not first else min(batch, left))
                    self.assertEqual(query["last"], not first and len(rows) in (0, left))
                    for i, a, b in rows:
                        self.assertEqual([a, b], [i//5-8, i%5-2])
                        self.assertEqual(i, len(seen) if first else i)
                        seen.append(i)
                    reply = dict(contract=self.digest, rows=[[i, a+b, a-b] for i, a, b in rows])
                    body = change(reply) if change else json.dumps(reply)+"\n"
                    try:
                        proc.stdin.write(body)
                        proc.stdin.flush()
                        if query["last"]:
                            proc.stdin.close()
                    except BrokenPipeError:
                        # It may refuse a reply before it has read all of it.
                        self.assertEqual(expect, 2)
                        with suppress(BrokenPipeError):
                            proc.stdin.close()
                else:
                    self.fail(proc.stderr.read())
                self.assertEqual(proc.stdout.read(), "")
                self.assertEqual(proc.wait(timeout=4), expect, query)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(query["status"], ("verified", "fail", "error")[expect], query)
        if expect != 2:
            self.assertEqual((seen[:90], len(seen)), (list(range(90)), 90 if expect else 1000))
            self.assertEqual((query.get("repeated"), query.get("pairs")), (None, None) if expect else (910, "sampled"))
            self.assertEqual(query["scope"], "external_observations")
            self.assertEqual(query["coverage"], "exhaustive")
            self.assertNotIn("worker", query)
            self.assertNotIn("proof_sha256", query)
            self.assertNotIn("final", query)
        return query

    def test_independent_runner_gets_every_case_and_matching_wire_hashes(self):
        for batch in (1, 32, 512):
            with self.subTest(batch=batch):
                result = self.execute(batch=batch)
                self.assertEqual((result["checks"], result["executed"], result["failed"]), (180,90,0))
                self.assertEqual((result["inputs"], result["observations"]), traces(-8,9))

    def test_collect_all_mismatches_and_keep_first(self):
        def faulty(reply):
            if reply["rows"]:
                reply["rows"][-1][2] = -50
            return json.dumps(reply)+"\n"

        result = self.execute(faulty, expect=1)
        self.assertEqual((result["failed"], result["checks"]), (3,180))
        self.assertEqual(result["first"], dict(index=31, input=[-2,-1], field="diff",
                                               expected=[-3,-1], actual=[-3,-50]))

    def test_an_answer_that_depends_on_earlier_rows_is_an_error(self):
        answered = []

        def late(reply):
            answered.extend(reply["rows"])
            if len(answered) > 137:
                reply["rows"][-1][2] += 1
            return json.dumps(reply)+"\n"

        self.assertIn("depends on earlier inputs", self.execute(late, expect=2)["reason"])

    def test_refuse_reordered_duplicate_truncated_extra_or_stale_data(self):
        def drift(reply):
            self.rule.write_text(RULE+"# intervening edit\n")
            return json.dumps(reply)+"\n"

        for mutate in (lambda r: json.dumps(dict(r, rows=r["rows"][1:]))+"\n",
                       lambda r: json.dumps(dict(r, rows=r["rows"][::-1]))+"\n",
                       lambda r: json.dumps(dict(r, rows=[r["rows"][0]]*90))+"\n",
                       lambda r: json.dumps(dict(r, contract="0"*64))+"\n",
                       lambda r: json.dumps(r).replace("[0, -10, -6]", "[0, false, -6]")+"\n",
                       lambda r: json.dumps(r).replace("[0, -10, -6]", "[0, -10.0, -6]")+"\n",
                       lambda r: json.dumps(r).replace("[0, -10, -6]", "[0, -10, -6, 0]")+"\n",
                       lambda r: json.dumps(r).replace('"rows":', '"rows":[],"rows":')+"\n",
                       lambda r: json.dumps(dict(r, final=True))+"\n",
                       lambda r: json.dumps(r), lambda r: json.dumps(r)+"\n ",
                       lambda r: (json.dumps(r)+"\n")*2, lambda r: "", drift):
            with self.subTest(line=mutate.__code__.co_firstlineno):
                self.execute(mutate, batch=90, expect=2)

    def test_deadline_includes_waiting_for_eof(self):
        with subprocess.Popen([BIN,"exchange",self.rule,"--timeout-ms","250"], text=True,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            for msg in map(json.loads, proc.stdout):
                print(json.dumps(dict(contract=msg["contract"], rows=[[i,a+b,a-b] for i,a,b in msg["rows"]])),
                      file=proc.stdin, flush=True)
                if msg["last"]:
                    break
            self.assertEqual(proc.wait(timeout=3), 2)
            error = json.loads(proc.stdout.read())
            self.assertEqual(error["status"], "error")
            self.assertIn("timeout", error["reason"])

    def test_positional_array_cannot_replace_named_reply(self):
        self.execute(lambda r: json.dumps([r["contract"], r["rows"]])+"\n", batch=90, expect=2)

    def test_refuse_invalid_domains_before_sending_any_rows(self):
        self.rule.write_text("flow large\nin x 0..100000000\nout v = x\n")
        proc = subprocess.run([BIN,"exchange",self.rule],input="",capture_output=True,text=True,timeout=5)
        self.assertEqual(proc.returncode, 2)
        self.assertIn("100000000", json.loads(proc.stdout)["reason"])


if __name__ == "__main__":
    unittest.main()
