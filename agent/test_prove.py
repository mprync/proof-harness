"""Exercise proof scope, completeness and rejection of sampled or damaged evidence."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from .project import Project, close, verify, shape
from .test_project import ROOT, RULE, WORKER, flow

ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()


class Proof(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manifest = self.root / "project.json"
        (self.root / "worker.py").write_text(WORKER)
        for key in ("A", "B"):
            (self.root / f"{key}.rf").write_text(RULE)
            (self.root / f"{key}.mode").write_text("good")
            (self.root / f"{key}.src").touch()

    def session(self, grouped=False):
        entries = [flow("A"), flow("B")]
        if grouped:
            for entry in entries:
                entry.update(group="both", worker=entries[0]["worker"], watch=entries[0]["watch"])
        self.manifest.write_text(json.dumps(dict(version=1, flows=entries, **{"global": []})))
        return self.project()

    def project(self):
        project = Project(ENGINE, self.manifest)

        def finish():
            for host in project.hosts.values():
                close(host)

        self.addCleanup(finish)
        return project

    def test_full_proof_is_repeatable_and_sampling_stays_separate(self):
        project = self.session()
        self.assertEqual(project.dispatch(dict(op="discover", id="A"))["flows"][0]["domain_rows"], 200)
        first = project.dispatch(dict(op="prove"))
        self.assertEqual((first["status"], first["full"], first["final"]), ("pass", True, True))
        self.assertEqual((first["flows"], first["rows"], first["checks"]), (2, 400, 1200))
        self.assertEqual(first["coverage"], "exhaustive")
        self.assertRegex(first["proof_sha256"], r"^[a-f0-9]{64}$")
        again = project.dispatch(dict(op="prove", summary=True))
        self.assertEqual(again, dict(first, reports={}))
        sample = project.dispatch(dict(op="check", summary=True))
        self.assertEqual(sample["rows"], 64)
        self.assertNotIn("proof_sha256", sample)
        self.assertEqual(sample["coverage"], "sampled")
        for key, report in first["reports"].items():
            request = report["request"]
            self.assertIs(request["exhaustive"], True)
            self.assertEqual(request["count"], 200)
            expected = dict(flow(key), count=200, seed=0, exhaustive=True)
            for bad in (dict(request, count=199), dict(request, exhaustive=1),
                        {k: v for k, v in request.items() if k != "exhaustive"}):
                with self.assertRaisesRegex(ValueError, "request"):
                    verify(dict(report, request=bad), expected, report["contract"], shape(RULE), True)

    def test_grouped_proof_covers_duplicate_cases_and_replays_failures(self):
        project = self.session(grouped=True)
        (self.root / "A.rf").write_text(RULE + "case 0 0 0\n" * 210)
        result = project.dispatch(dict(op="prove"))
        self.assertEqual((result["status"], result["rows"]), ("pass", 400))
        self.assertEqual(len({r["pid"] for r in result["reports"].values()}), 1)
        (self.root / "A.mode").write_text("wrong")
        broken = project.dispatch(dict(op="prove", summary=True))
        self.assertEqual((broken["status"], broken["rows"]), ("fail", 400))
        self.assertNotIn("proof_sha256", broken)
        self.assertEqual(broken["reports"]["A"]["failed"], 200)
        self.assertEqual(project.dispatch(dict(op="replay", id="A"))["field"], "total")

    def test_a_changed_path_cannot_certify_the_whole_project(self):
        project = self.session()
        (self.root / "B.src").unlink()
        one = project.dispatch(dict(op="prove", paths=["A.src"]))
        self.assertEqual((one["status"], one["full"], one["final"]), ("partial", False, True))
        self.assertEqual((one["flows"], one["rows"], list(one["reports"])), (1, 200, ["A"]))
        (self.root / "A.mode").write_text("wrong")
        failed = project.dispatch(dict(op="prove", paths=["A.mode"]))
        self.assertEqual((failed["status"], failed["full"]), ("fail", False))
        self.assertEqual(project.dispatch(dict(op="replay", id="A"))["field"], "total")
        (self.root / "B.src").touch()
        (self.root / "A.mode").write_text("good")
        all_flows = project.dispatch(dict(op="prove", paths=["unknown.file"]))
        self.assertEqual((all_flows["status"], all_flows["fallback"], all_flows["rows"]), ("pass", True, 400))
        with self.assertRaises(ValueError):
            project.dispatch(dict(op="prove", paths=[]))

    def test_preflight_rejects_oversize_before_any_build_or_worker(self):
        project = self.session()
        (self.root / "B.rf").write_text(RULE.replace("x 0..9", "x 0..9999999999"))
        with patch.object(project, "host") as host, self.assertRaisesRegex(ValueError, "B.*100000000"):
            project.dispatch(dict(op="prove"))
        host.assert_not_called()
        self.assertIsNone(project.failed_check)
        self.assertIsNone(project.dispatch(dict(op="discover", id="B"))["flows"][0]["domain_rows"])
        result = project.dispatch(dict(op="check"))
        self.assertEqual(result["status"], "pass")

    def test_partial_replay_rejects_a_changed_sibling_build_input(self):
        self.session()
        doc = json.loads(self.manifest.read_bytes())
        for item in doc["flows"]:
            item["build"] = [sys.executable, "-B", "-c", "pass"]
        self.manifest.write_text(json.dumps(doc))
        (self.root / "A.mode").write_text("wrong")
        project = self.project()
        failure = project.dispatch(dict(op="prove", paths=["A.src"]))
        self.assertEqual((failure["status"], failure["full"]), ("fail", False))
        self.assertEqual(project.dispatch(dict(op="replay", id="A"))["field"], "total")
        (self.root / "B.src").write_text("changed")
        with self.assertRaisesRegex(ValueError, "changed"):
            project.dispatch(dict(op="replay", id="A"))

    def test_proof_receipt_cannot_be_relabelled_as_a_smaller_project(self):
        subset = self.session().dispatch(dict(op="prove", paths=["A.src"]))
        doc = json.loads(self.manifest.read_bytes())
        doc["flows"].pop()
        self.manifest.write_text(json.dumps(doc))
        small = self.project().dispatch(dict(op="prove"))
        self.assertEqual((subset["full"], small["full"]), (False, True))
        self.assertNotEqual(subset["proof_sha256"], small["proof_sha256"])

    def test_receipt_tracks_exact_declared_inputs_in_scope(self):
        self.session()
        doc = json.loads(self.manifest.read_bytes())
        doc["global"] = ["common"]
        (self.root / "common").write_text("one")
        self.manifest.write_text(json.dumps(doc))
        project = self.project()

        def digest():
            return project.dispatch(dict(op="prove", paths=["A.src"]))["proof_sha256"]

        first = digest()
        (self.root / "B.src").write_text("unrelated")
        self.assertEqual(digest(), first)
        (self.root / "A.src").write_text("real change, same outputs")
        second = digest()
        self.assertNotEqual(second, first)
        (self.root / "common").write_text("two")
        self.assertNotEqual(digest(), second)
        (self.root / "A.src").write_text("")
        (self.root / "common").write_text("one")
        self.assertEqual(digest(), first)

    def test_exhaustive_rechecks_stay_resident_and_never_issue_a_receipt(self):
        project = self.session()
        edit = {"op": "recheck", "paths": ["A.rf"], "exhaustive": True}
        first = project.dispatch(edit)
        self.assertEqual((first["status"], first["final"], first["rows"]), ("partial", False, 200))
        self.assertEqual(first["coverage"], "exhaustive")
        self.assertNotIn("proof_sha256", first)
        self.assertEqual(first["reports"]["A"]["pid"], project.dispatch(edit)["reports"]["A"]["pid"])
        (self.root / "A.rf").write_text(RULE.replace("+ 1", "+ 2"))
        bad = project.dispatch(dict(edit, summary=True))
        self.assertEqual((bad["status"], bad["reports"]["A"]["failed"]), ("fail", 200))
        self.assertNotIn("proof_sha256", bad)
        (self.root / "A.rf").write_text(RULE)
        all_edits = project.dispatch(dict(edit, paths=["A.src", "B.src"], summary=True))
        self.assertEqual((all_edits["status"], all_edits["rows"], all_edits["final"]), ("preview", 400, False))
        self.assertNotIn("proof_sha256", all_edits)
        final = project.dispatch({"op": "prove"})
        self.assertTrue(final["proof_sha256"])
        self.assertNotEqual(first["reports"]["A"]["pid"], final["reports"]["A"]["pid"])
        for value in (0, 1, "true", None):
            with self.assertRaises(ValueError):
                project.dispatch(dict(edit, exhaustive=value))
        with self.assertRaises(ValueError):
            project.dispatch(dict(edit, op="prove", exhaustive=False))

    def test_grouped_proof_reads_each_rule_once_and_checks_for_intervening_edits(self):
        project = self.session(grouped=True)
        opens = []
        original = open

        def track(path, *args, **kwargs):
            if not isinstance(path, int) and Path(path).suffix == ".rf":
                opens.append(Path(path).name)
            return original(path, *args, **kwargs)

        with patch("builtins.open", track), patch("io.open", track):
            self.assertEqual(project.dispatch({"op":"prove"})["status"], "pass")
        self.assertEqual(opens, ["A.rf", "B.rf"])
        prepare = project.prepare_batch

        def edit(keys, final):
            (self.root/"A.rf").write_text(RULE.replace("+ 1", "+ 2"))
            return prepare(keys, final)

        with patch.object(project, "prepare_batch", edit):
            with self.assertRaisesRegex(ValueError, "changed"):
                project.dispatch({"op":"prove"})
        self.assertEqual(project.dispatch({"op":"prove"})["status"], "fail")
        self.assertEqual(project.dispatch({"op":"replay", "id":"A"})["field"], "total")


if __name__ == "__main__":
    unittest.main()
