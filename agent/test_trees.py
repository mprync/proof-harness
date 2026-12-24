"""Language-independent source folders affect only the flows declaring them."""
from contextlib import ExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from .project import Project, close
from .test_project import ROOT

ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT/"target/release/proof-harness")).resolve()


class Trees(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root/"project.json"
        self.extra = self.root/"src"/"models"
        self.extra.mkdir(parents=True)
        (self.root/"other").mkdir()
        (self.root/"app.py").write_text("""from src.calculate import add
""")
        self.source = self.root/"src"/"calculate.py"
        self.source.write_text("def add(x): return x+1\n")
        (self.root/"other.py").write_text("def add(x): return x+1\n")
        flows = []
        for key, tree, filename in (("A","src","app.py"),("B","other","other.py")):
            (self.root/(key+".rf")).write_text("flow add\nin x 1..3\nout plus=x+1\n")
            flows.append(dict(id=key,contract=key+".rf",worker=[sys.executable,filename], trees=[tree]))
        self.doc = dict(version=1,flows=flows,shared=dict(call={"name":"add"},checkpoint=True,
                        count=2,seed=42,watch=[],dependencies=[]),**{"global":[]})
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.doc))

    def session(self):
        project = Project(ENGINE,self.path)
        def finish():
            with ExitStack() as stack:
                for h in project.hosts.values():
                    stack.callback(close,h)
        self.addCleanup(finish)
        return project

    def test_new_removed_renamed_and_same_timestamp_inputs_affect_only_their_journey(self):
        p = self.session()
        def run(n, status="pass"):
            result = p.dispatch(dict(op="prove",summary=True))
            self.assertEqual(result["status"],status,result)
            self.assertEqual(result["checkpoint"]["executed"],n)
            return result.get("proof_sha256")
        first = run(2)
        self.assertEqual(run(0),first)
        new = self.extra/"surcharge.ini"
        new.write_text("000")
        self.assertNotEqual(run(1),first)
        self.assertEqual([k["id"] for k in p.dispatch(dict(op="discover",path="src/models/new.py"))["flows"]],["A"])
        self.assertEqual(p.dispatch(dict(op="discover",path="src-alt/new.py"))["flows"],[])
        renamed = new.rename(self.extra/"renamed.ini")
        run(1)
        renamed.unlink()
        self.assertEqual(run(1),first)
        prev = self.source.stat()
        self.source.write_text("def add(x): return x+2\n")
        os.utime(self.source,ns=(prev.st_atime_ns,prev.st_mtime_ns))
        run(1,"fail")
        (self.extra/"changed").touch()
        with self.assertRaisesRegex(ValueError,"changed"):
            p.dispatch(dict(op="replay",id="A"))

    def test_a_file_beside_the_root_is_in_no_tree_of_the_root(self):
        from .trees import SourceTrees
        trees = SourceTrees(self.root, {"A": {"hook": {"source": str(self.root/"fee.rs")}}}, {})
        self.assertEqual((list(trees.matches("fees/tax.rs")), list(trees.matches("../src/tax.rs"))), (["A"], []))

    def test_resident_worker_reloads_imports_even_when_edited_paths_are_new(self):
        p = self.session()
        request = dict(op="recheck",paths=["src/calculate.py"],exhaustive=True)
        before = p.dispatch(request)
        self.assertEqual(before["status"],"partial")
        self.source.write_text("def add(x): return x+2\n")
        after = p.dispatch(request)
        self.assertEqual(after["status"],"fail")
        self.assertNotEqual(before["reports"]["A"]["pid"],after["reports"]["A"]["pid"])
        self.source.write_text("def add(x): return x+1\n")
        good = p.dispatch(dict(op="prove", paths=["src/models/removed.txt"]))
        self.assertEqual((good["fallback"],good["status"],good["flows"]),(False,"partial",1))
        (self.root/"other").rmdir()
        self.assertEqual(p.dispatch(dict(op="prove",paths=["src"]))["status"],"partial")
        with self.assertRaises(OSError):
            p.dispatch(dict(op="prove"))

    def test_directory_membership_cannot_change_during_execution(self):
        (self.root/"app.py").write_text("""from pathlib import Path
def add(x):
    Path("src/new-file").touch()
    return x+1
""")
        with self.assertRaisesRegex(ValueError,"changed"):
            self.session().dispatch(dict(op="prove"))

    def test_unsupported_trees_never_get_a_green_result(self):
        for dirs in (["."],["src","./src"],[".."],"src",[str(self.root)], [None]):
            with self.subTest(dirs=dirs), self.assertRaises(ValueError):
                self.doc["flows"][0]["trees"] = dirs
                self.save()
                self.session().dispatch(dict(op="prove"))
        self.doc["flows"][0]["trees"] = ["src"]
        self.save()
        (self.extra/"cycle").symlink_to(self.root/"src")
        with self.assertRaisesRegex(ValueError,"symlink"):
            self.session().dispatch(dict(op="prove"))

    def test_shared_builder_receives_the_combined_tree_members_even_for_a_partial_proof(self):
        (self.root/"build.py").write_text("""import json, os
from pathlib import Path
files = json.loads(Path(os.environ["PROOF_HARNESS_BUILD_INPUTS"]).read_bytes())
with Path("builds").open("a") as output:
    print(json.dumps(files), file=output)
""")
        self.doc["shared"]["build"] = [sys.executable,"build.py"]
        self.save()
        p = self.session()
        request = dict(op="prove",paths=["A.rf"])
        self.assertEqual(p.dispatch(request)["status"],"partial")
        self.assertEqual(p.dispatch(request)["checkpoint"]["reused"],1)
        sibling = self.root/"other"/"helper.txt"
        sibling.write_text("new")
        self.assertEqual(p.dispatch(request)["checkpoint"]["executed"],1)
        builds = list(map(json.loads,(self.root/"builds").read_text().splitlines()))
        self.assertEqual(len(builds),2)
        self.assertIn(str(self.source),builds[0])
        self.assertIn(str(sibling),builds[-1])


if __name__ == "__main__":
    unittest.main()
