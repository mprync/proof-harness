"""Manifest and selection checks without starting an engine."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from .manifest import load
from .project import Project


SHARED = dict(count=32, seed=42, watch=["worker.py"], worker=["python3", "worker.py"],
              dependencies=["common.src"], build=["make"], cwd=".", group="pair")
FLOWS = [dict(id=key, contract=f"{key}.rf") for key in "AB"]


def encode(shared, flows=FLOWS):
    return json.dumps({"version": 1, "global": ["lock"], "shared": shared, "flows": flows}).encode()


class SharedManifest(unittest.TestCase):
    def test_same_as_explicit_flows(self):
        explicit = {"version": 1, "global": ["lock"], "flows": [f | SHARED for f in FLOWS]}
        expected = load(json.dumps(explicit).encode())
        self.assertEqual(load(encode(SHARED)), expected)
        self.assertEqual(load(encode({}, explicit["flows"])), expected)

    def test_shared_dependencies_select_both_without_global_fallback(self):
        with TemporaryDirectory() as tmp:
            manifest = Path(tmp) / "project.json"
            manifest.write_bytes(encode(SHARED))
            project = Project("unused", manifest)
            def selection(ids, final, fallback, *_, prove=False):
                return list(ids), fallback, final, prove

            with patch.object(project, "check", selection):
                for path, ids in (("A.rf", ["A"]), ("worker.py", ["A", "B"]),
                                  ("common.src", ["A", "B"]), ("lock", ["A", "B"])):
                    request = dict(op="recheck", paths=[path])
                    expected = (ids, path == "lock")
                    self.assertEqual(project.dispatch(request), (*expected, False, False))
                    self.assertEqual(project.dispatch(dict(request, exhaustive=True)), (*expected, False, True))
                    self.assertEqual(project.dispatch(dict(request, op="prove")), (*expected, True, True))

    def test_rejects_overlaps_and_malformed_flows(self):
        for key, value in SHARED.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                load(encode(SHARED, [FLOWS[0], FLOWS[1] | {key: value}]))
        for flow in (None, [], "A", 1, {}, {"id": "A"}, {"contract": "A.rf"}, dict(FLOWS[0], seed=7)):
            with self.subTest(flow=flow), self.assertRaises(ValueError):
                load(encode(SHARED, [flow]))

    def test_rejects_invalid_shared_fields(self):
        for shared in (None, [], "x", False, dict(SHARED, extra=1), dict(SHARED, count=True),
                       dict(SHARED, worker="cmd"), dict(SHARED, watch=["B.rf"]), dict(SHARED, build=[])):
            with self.subTest(shared=shared), self.assertRaises(ValueError):
                load(encode(shared))
        for key in ("id", "contract"):
            flow = FLOWS[0].copy()
            shared = SHARED | {key: flow.pop(key)}
            with self.subTest(key=key), self.assertRaises(ValueError):
                load(encode(shared, [flow]))


if __name__ == "__main__":
    unittest.main()
