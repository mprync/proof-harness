"""Public CLI acceptance tests with a throwaway contract and hostile worker fixtures."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
BIN = HERE.parents[1] / "target/release/proof-harness"
TOY = "flow sample\nin a 0..20\nin b -5..5\nout sum=a+b\nout diff=a-b\ncase 10 3\n"


class Interface(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder=Path(tmp.name)
        self.path=self.folder/'scenario.rf'
        self.path.write_text(TOY)

    def command(self, *opts, mode="clean", action="run"):
        return [BIN,action,self.path,*opts,'--',sys.executable,HERE/'echo.py',mode]

    def invoke(self, *opts, mode="clean", code=0, action="run"):
        p=subprocess.run(self.command(*opts,mode=mode,action=action),text=True,capture_output=True,timeout=6)
        self.assertEqual(p.returncode,code,(p.stdout,p.stderr))
        return json.loads(p.stdout)

    def test_batch_independent(self):
        a=self.invoke("--batch","1","--count","513")
        b=self.invoke("--batch","512","--count","513")
        self.assertEqual((a['status'],a['executed'],a['checks']),('pass',513,1026))
        self.assertEqual(a["observations"], b["observations"])
        self.assertEqual(a['worker'],b['worker'])

    def test_malformed_worker(self):
        for mode in ["key","hang","exit","short","sequence","extra","crash","tail"]:
            with self.subTest(mode=mode):
                r=self.invoke("--timeout-ms","400","--count","2",mode=mode,code=2)
                self.assertEqual(r["status"],"error")

    def test_replay(self):
        file=self.folder/'run.json'
        a=self.invoke("--count","31","--save",file,mode="wrong",code=1)
        self.assertEqual(a['first']['field'],'sum')
        self.assertEqual(a['first']['input'],[10,3])
        b=self.invoke(file,mode="wrong",action="replay",code=1)
        self.assertEqual(b["observations"],a["observations"])
        self.invoke(file,mode="clean",action="replay",code=2)
        self.path.write_text(TOY+"# changed\n")
        self.invoke(file,mode="wrong",action="replay",code=2)

    def test_hot_contract_and_worker(self):
        script=self.folder/'observations.py'
        script.write_text((HERE/'echo.py').read_text())
        with subprocess.Popen([BIN,'serve',self.path,'--',sys.executable,script],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as p:
            try:
                def ask(**args):
                    print(json.dumps(args),file=p.stdin,flush=True)
                    return json.loads(p.stdout.readline())
                a=ask(op='run',count=19)
                self.path.write_text(TOY.replace("a+b","a+b+1"))
                b=ask(op='run',count=19)
                self.assertEqual(b['pid'],a['pid'])
                self.assertEqual(b['failed'],19)
                self.path.write_text("bad")
                self.assertEqual(ask(op='run',count=1)['status'],'error')
                self.path.write_text(TOY)
                script.write_text(script.read_text().replace("a+b+bad","a+b+2"))
                c=ask(op='run',count=19)
                self.assertNotEqual(c['worker'],a['worker'])
                self.assertNotEqual(c['pid'],a['pid'])
                self.assertEqual(c['failed'],19)
                p.stdin.close()
                self.assertEqual(p.wait(timeout=4),0)
            finally:
                if p.poll() is None:
                    p.kill()


if __name__ == "__main__":
    unittest.main()
