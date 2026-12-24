"""Text, decimals, booleans and expected errors through each caller, checked with planted defects."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from .manifest import proof_size, typed
from .project import Project, close

ROOT = Path(__file__).resolve().parents[1]
ENGINE = Path(os.environ.get("PROOF_HARNESS_BIN", ROOT / "target/release/proof-harness")).resolve()
RULE = """flow charge
in tier "gold" "basic" ""   # The empty tier is refused.
in amount 0.00..2.00
in rush bool
fails tier == "" "{error}"
let rate = if(tier == "gold", 0.05, 0.10)
out label = if(rush, "Rush", "Normal")
out fee = round(amount * rate, 2)
out free bool = amount == 0
"""
PYTHON = """from decimal import Decimal, ROUND_HALF_EVEN
def charge(tier, amount, rush):
    if tier == "":
        raise LookupError("no tier")
    fee = (amount * Decimal("0.05" if tier == "gold" else "0.10")).quantize(Decimal("0.01"), ROUND_HALF_EVEN)
    return {"label": "Rush" if rush else "Normal", "fee": fee, "free": amount == 0}
"""
NODE = """class LookupError extends Error {}
export async function charge(tier, amount, rush) {
    if (tier === "") throw new LookupError("no tier");
    // Whole tenths of a cent, so half-even needs no floating point.
    const n = Math.round(amount * 100) * (tier === "gold" ? 5 : 10);
    let cents = Math.floor(n / 100), rest = n % 100;
    if (rest > 50 || rest === 50 && cents % 2) cents++;
    return {label: rush ? "Rush" : "Normal", fee: cents / 100, free: amount === 0};
}
"""
RUBY = """require "bigdecimal"
class LookupError < StandardError; end
def charge(tier, amount, rush:)
  raise LookupError, "no tier" if tier == ""
  fee = (amount * BigDecimal(tier == "gold" ? "0.05" : "0.10")).round(2, :half_even)
  { label: rush ? "Rush" : "Normal", fee: fee, free: amount.zero? }
end
"""
PHP = """<?php
declare(strict_types=1);
namespace Shop;
class LookupError extends \\Exception {}
class Prices {
    public static function charge(string $tier, string $amount, bool $rush): array {
        if ($tier === "") throw new LookupError("no tier");
        // Whole tenths of a cent, so half-even needs no floating point.
        $n = (int) str_replace(".", "", $amount) * ($tier === "gold" ? 5 : 10);
        $cents = intdiv($n, 100);
        $rest = $n % 100;
        if ($rest > 50 || $rest === 50 && $cents % 2) $cents++;
        return ["label" => $rush ? "Rush" : "Normal", "fee" => $cents / 100, "free" => (float) $amount === 0.0];
    }
}
"""
GO = """package shop

import (
    "encoding/json"
    "math/big"
)

type LookupError struct{}

func (*LookupError) Error() string { return "no tier" }

type Answer struct {
    Label string      `json:"label"`
    Fee   json.Number `json:"fee"`
    Free  bool        `json:"free"`
}

func charge(tier string, amount json.Number, rush bool) (Answer, error) {
    if tier == "" {
        return Answer{}, &LookupError{}
    }
    value, _ := new(big.Rat).SetString(string(amount))
    n := new(big.Rat).Mul(value, big.NewRat(100, 1)).Num().Int64() * 10
    if tier == "gold" {
        n /= 2
    }
    cents, rest := n/100, n%100
    if rest > 50 || rest == 50 && cents%2 == 1 {
        cents++
    }
    label := "Normal"
    if rush {
        label = "Rush"
    }
    return Answer{label, json.Number(big.NewRat(cents, 100).FloatString(2)), value.Sign() == 0}, nil
}
"""
NET = """namespace Shop;
internal sealed class LookupError(string message) : Exception(message);
internal sealed record Answer(string Label, decimal Fee, bool Free);
internal static class Prices {
    internal static async Task<Answer> Charge(string tier, decimal amount, bool rush) {
        await Task.Yield();
        if (tier == "") throw new LookupError("no tier");
        decimal fee = Math.Round(amount * (tier == "gold" ? 0.05m : 0.10m), 2, MidpointRounding.ToEven);
        return new Answer(rush ? "Rush" : "Normal", fee, amount == 0);
    }
}
"""
RUST = """use std::{fmt, str::FromStr};

/// Whole cents, written as a decimal.
pub struct Money(i64);
impl FromStr for Money {
    type Err = String;
    fn from_str(text: &str) -> Result<Self, String> {
        let (whole, part) = text.split_once('.').ok_or("no cents")?;
        let cents: i64 = part.parse().map_err(|_| "bad cents")?;
        Ok(Money(whole.parse::<i64>().map_err(|_| "bad units")? * 100 + cents))
    }
}
impl fmt::Debug for Money {
    fn fmt(&self, out: &mut fmt::Formatter) -> fmt::Result { write!(out, "{}.{:02}", self.0 / 100, self.0 % 100) }
}
#[derive(Debug)]
struct Answer { label: &'static str, fee: Money, free: bool }
#[derive(Debug)]
enum Refusal { LookupError(&'static str), Closed }

async fn charge(tier: &str, amount: Money, rush: bool) -> Result<Answer, Refusal> {
    if tier.is_empty() { return Err(Refusal::LookupError("no tier")); }
    let n = amount.0 * if tier == "gold" { 5 } else { 10 };
    let (mut cents, rest) = (n / 100, n % 100);
    if rest > 50 || rest == 50 && cents % 2 == 1 { cents += 1; }
    Ok(Answer { label: if rush { "Rush" } else { "Normal" }, fee: Money(cents), free: amount.0 == 0 })
}
"""
JAVA = """import java.math.*;
import java.util.concurrent.CompletableFuture;

class Shop {
    enum Tier { gold, basic }
    record Answer(String label, BigDecimal fee, boolean free) {}
    static class LookupError extends RuntimeException { LookupError(String text) { super(text); } }

    static CompletableFuture<Answer> charge(String tier, BigDecimal amount, boolean rush) {
        return CompletableFuture.supplyAsync(() -> {
            if (tier.isEmpty()) throw new LookupError("no tier");
            BigDecimal rate = new BigDecimal(Tier.valueOf(tier) == Tier.gold ? "0.05" : "0.10");
            return new Answer(rush ? "Rush" : "Normal", amount.multiply(rate).setScale(2, RoundingMode.HALF_EVEN),
                              amount.signum() == 0);
        });
    }
}
"""
C = """#include <stdbool.h>
#include <stdio.h>
#include <string.h>

typedef struct { const char *label, *error; char fee[24]; bool free; } Answer;

Answer charge(const char *tier, const char *amount, const bool rush) {
    long units = 0, part = 0;
    sscanf(amount, "%ld.%2ld", &units, &part);
    long n = (units * 100 + part) * (strcmp(tier, "gold") ? 10 : 5), cents = n / 100, rest = n % 100;
    if (rest > 50 || (rest == 50 && cents % 2)) cents++;
    Answer answer = {rush ? "Rush" : "Normal", *tier ? NULL : "LookupError", "", units + part == 0};
    snprintf(answer.fee, sizeof answer.fee, "%ld.%02ld", cents / 100, cents % 100);
    return answer;
}
"""
CPP = """#include <future>
#include <ostream>
#include <stdexcept>
#include <string>

namespace shop {
/// Whole cents, written as a decimal.
struct Money {
    long cents;
    explicit Money(long cents) : cents(cents) {}
    explicit Money(const std::string& text)
        : cents(std::stol(text) * 100 + std::stol(text.substr(text.find('.') + 1))) {}
    friend std::ostream& operator<<(std::ostream& out, const Money& money) {
        return out << money.cents / 100 << '.' << money.cents / 10 % 10 << money.cents % 10;
    }
};
struct LookupError : std::runtime_error { using runtime_error::runtime_error; };
class Answer {
    Money fee_;
public:
    std::string label;
    bool free;
    Answer(Money fee, std::string label, bool free) : fee_(fee), label(std::move(label)), free(free) {}
    const Money& fee() const { return fee_; }
};
class Prices {
public:
    std::future<Answer> charge(const std::string& tier, Money amount, bool rush) const {
        return std::async(std::launch::deferred, [=] {
            if (tier.empty()) throw LookupError("no tier");
            long n = amount.cents * (tier == "gold" ? 5 : 10), cents = n / 100, rest = n % 100;
            if (rest > 50 || (rest == 50 && cents % 2)) cents++;
            return Answer(Money(cents), rush ? "Rush" : "Normal", amount.cents == 0);
        });
    }
};
}
"""
SWIFT = """import Foundation

enum Refusal: Error { case LookupError(String), Closed }
enum Tier: String { case gold, basic, none = "" }
struct Answer { let label: String, fee: Decimal, free: Bool }

actor Prices {
    func charge(_ tier: Tier, amount: Decimal, isRush rush: Bool = false) async throws -> Answer {
        if tier == .none { throw Refusal.LookupError("no tier") }
        var exact = amount * Decimal(string: tier == .gold ? "0.05" : "0.10")!, fee = Decimal()
        NSDecimalRound(&fee, &exact, 2, .bankers)
        return Answer(label: rush ? "Rush" : "Normal", fee: fee, free: amount == 0)
    }
}
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve() / "typed project"
        self.root.mkdir()
        self.rule = self.root / "charge.rf"
        self.rule.write_text(RULE.format(error="LookupError"))

    def project(self, *flows, **shared):
        base = dict(contract="charge.rf", seed=1, count=16, dependencies=[], watch=[])
        flows = [{**base, "id": f"F{i}", **shared, **flow} for i, flow in enumerate(flows)]
        manifest = self.root / "proof.json"
        manifest.write_text(json.dumps(dict(version=1, **{"global": []}, flows=flows)))
        project = Project(ENGINE, manifest)
        self.addCleanup(lambda: [close(host) for host in project.hosts.values()])
        return project

    def prove(self, project, status="pass", **options):
        reply = project.dispatch(dict(op="prove", **options))
        self.assertEqual(reply["status"], status, reply)
        self.assertEqual("proof_sha256" in reply, reply["status"] == "pass" and reply["coverage"] == "exhaustive")
        return reply

    def first(self, project, key="F0"):
        return self.prove(project, "fail")["reports"][key]["first"]

    def edit(self, path, old, new):
        source = path.read_text()
        self.assertEqual(source.count(old), 1, old)
        path.write_text(source.replace(old, new))


class Callers(Case):
    def check(self, flow, path, text, money, error, *, message="no tier"):
        """Each planted defect is (old, new)."""
        original = path.read_text()
        clean = self.prove(self.project(flow))
        self.assertEqual((clean["rows"], clean["coverage"]), (1206, "exhaustive"))
        for (old, new), field in ((text, "label"), (money, "fee"), (error, "error")):
            path.write_text(original)
            with self.subTest(field):
                self.edit(path, old, new)
                project = self.project(flow)
                first = self.first(project)
                self.assertEqual(first["field"], field, first)
                self.assertNotEqual(first["values"]["expected"][field], first["values"]["actual"][field])
                if field == "error":
                    self.assertIn(message, first["values"]["actual"]["error"])
                again = project.dispatch(dict(op="replay", id="F0"))
                self.assertEqual((again["status"], again["values"]["actual"]),
                                 ("fail", first["values"]["actual"]), again)
                small = project.dispatch(dict(op="replay", id="F0", budget=100))
                self.assertEqual((small["status"], small["field"]), ("fail", field), small)

    def test_python(self):
        path = self.root / "shop.py"
        path.write_text(PYTHON)
        self.check(dict(worker=[sys.executable, "shop.py"], call=dict(name="charge")), path,
                   ('"Rush"', '"RUSH"'), ("ROUND_HALF_EVEN)\n", "'ROUND_HALF_UP')\n"),
                   ("raise LookupError", "raise KeyError"))

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_node(self):
        path = self.root / "shop.mjs"
        path.write_text(NODE)
        self.check(dict(worker=["node", "shop.mjs"], call=dict(name="charge")), path,
                   ('"Rush"', '"Rush "'), (" && cents % 2", ""), ("new LookupError", "new TypeError"))

    @unittest.skipUnless(shutil.which("ruby"), "requires Ruby")
    def test_ruby(self):
        path = self.root / "shop.rb"
        path.write_text(RUBY)
        self.check(dict(worker=["ruby", "shop.rb"], call=dict(name="charge")), path,
                   ('"Rush"', '"RUSH"'), (":half_even", ":half_up"), ("raise LookupError", "raise KeyError"))

    @unittest.skipUnless(shutil.which("php"), "requires PHP")
    def test_php(self):
        path = self.root / "shop.php"
        path.write_text(PHP)
        self.check(dict(worker=["php", "shop.php"], call=dict(name="charge", init="Shop\\Prices")), path,
                   ('"Rush"', '"rush"'), (" && $cents % 2", ""), ("new LookupError", "new \\TypeError"))

    @unittest.skipUnless(shutil.which("go"), "requires Go")
    def test_go(self):
        (self.root / "go.mod").write_text("module shop\n\ngo 1.22\n")
        path = self.root / "shop.go"
        path.write_text(GO)
        self.check(dict(hook="shop.go:charge"), path, ('"Rush"', '"rush"'), (" && cents%2 == 1", ""),
                   ("return Answer{}, &LookupError{}", 'panic("no tier")'))

    @unittest.skipUnless(shutil.which("dotnet"), "requires .NET SDK")
    def test_dotnet(self):
        (self.root / "Shop.csproj").write_text("""<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup>
<TargetFramework>net10.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable>
</PropertyGroup></Project>""")
        path = self.root / "Prices.cs"
        path.write_text(NET)
        self.check(dict(hook="Shop.csproj:Shop.Prices.Charge"), path, ('"Rush"', '"rush"'),
                   ("ToEven", "AwayFromZero"), ("new LookupError", "new ArgumentException"))

    @unittest.skipUnless(shutil.which("rustc"), "requires Rust")
    def test_rust(self):
        path = self.root / "shop.rs"
        path.write_text(RUST)
        self.check(dict(hook="shop.rs:charge"), path, ('"Rush"', '"rush"'), (" && cents % 2 == 1", ""),
                   ('Err(Refusal::LookupError("no tier"))', "Err(Refusal::Closed)"), message="Closed")

    @unittest.skipUnless(shutil.which("javac"), "requires a JDK")
    def test_java(self):
        path = self.root / "Shop.java"
        path.write_text(JAVA)
        self.check(dict(hook="Shop.java:charge"), path, ('"Rush"', '"rush"'), ("HALF_EVEN", "HALF_UP"),
                   ("new LookupError", "new IllegalStateException"))

    @unittest.skipUnless(shutil.which("cc"), "requires a C compiler")
    def test_c(self):
        # C cannot raise, so its error is one more observation.
        self.rule.write_text(RULE.replace('fails tier == "" "{error}"', 'out error = if(tier == "", "LookupError", null)'))
        path = self.root / "shop.c"
        path.write_text(C)
        self.check(dict(hook="shop.c:charge"), path, ('"Rush"', '"rush"'), (" && cents % 2", ""),
                   ('"LookupError"', '"Closed"'), message="Closed")

    @unittest.skipUnless(shutil.which("c++"), "requires a C++ compiler")
    def test_cpp(self):
        path = self.root / "shop.cpp"
        path.write_text(CPP)
        self.check(dict(hook="shop.cpp:shop.Prices:charge"), path, ('"Rush"', '"rush"'), (" && cents % 2", ""),
                   ('LookupError("no tier")', 'std::out_of_range("no tier")'))

    @unittest.skipUnless(shutil.which("swiftc"), "requires Swift")
    def test_swift(self):
        path = self.root / "Shop.swift"
        path.write_text(SWIFT)
        self.check(dict(hook="Shop.swift:Prices:charge"), path, ('"Rush"', '"rush"'), (".bankers", ".plain"),
                   ('Refusal.LookupError("no tier")', "Refusal.Closed"), message="Closed")


class Verdicts(Case):
    def setUp(self):
        super().setUp()
        self.app = self.root / "shop.py"
        self.rule.write_text("flow half\nin n 0..99\nout y = n\n")
        self.flow = dict(worker=[sys.executable, "shop.py"], call=dict(name="half"))

    def test_an_integer_rule_names_the_input_that_raises(self):
        self.app.write_text("def half(n):\n if n == 41: raise OverflowError('bad')\n return n\n")
        project = self.project(self.flow)
        report = self.prove(project, "fail")["reports"]["F0"]
        self.assertEqual((report["failed"], report["first"]["input"]), (1, [41]))
        self.assertEqual(report["first"]["values"]["actual"], {"y": "raised OverflowError: bad"})
        self.assertEqual(project.dispatch(dict(op="replay", id="F0"))["status"], "fail")
        # The binary caller returns once the error is fixed.
        self.app.write_text("def half(n):\n return n\n")
        self.prove(project)
        self.assertFalse(project.values["F0"])

    def test_a_second_attempt_never_passes(self):
        # Fails on the first launch only, so the retry agrees with every row.
        self.app.write_text("import os\ndef half(n):\n if n == 41 and not os.path.exists('ran'):\n"
                            "  open('ran','w').close()\n  raise OSError('once')\n return n\n")
        for flows in ([self.flow], [dict(self.flow, group="g"), dict(self.flow, group="g")]):
            with self.subTest(len(flows)):
                (self.root / "ran").unlink(missing_ok=True)
                self.prove(self.project(*flows), "error")
                self.assertTrue((self.root / "ran").exists())

    def test_a_grouped_rule_that_raises_leaves_the_others_proved(self):
        (self.root / "low.rf").write_text("flow low\nin n 0..9\nout y = n\n")
        self.app.write_text("def half(n):\n if n == 41: raise OverflowError('bad')\n return n\n")
        project = self.project(dict(self.flow, group="g"), dict(self.flow, group="g", contract="low.rf"))
        reports = self.prove(project, "fail")["reports"]
        self.assertEqual(reports["F0"]["first"]["input"], [41])
        self.assertEqual({k: r["status"] for k, r in reports.items()}.get("F1", "pass"), "pass")

    def test_exact_money_is_not_binary_floating_point(self):
        self.rule.write_text("flow sum\nin a 0.00..0.30\nin b 0.00..0.30\nout y = a + b\n")
        self.app.write_text("def half(a, b):\n return a + b\n")
        self.prove(self.project(self.flow))
        self.app.write_text("def half(a: float, b: float):\n return a + b\n")
        first = self.first(self.project(self.flow))
        self.assertEqual(first["values"]["input"], {"a": "0.01", "b": "0.05"})

    def test_annotated_enums_dataclasses_and_nested_decimals(self):
        self.rule.write_text('flow line\nin s "a" "b"\nin p 1.00..1.10\nfails s == "b" "Missing"\n'
                             'out y = if(p == 1.05, {"side": "a", "price": 1.05}, null)\n')
        self.app.write_text("""from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
class Side(Enum):
    A = "a"
    B = "b"
class Missing(Exception): pass
@dataclass
class Line:
    side: Side
    price: Decimal
def half(side: Side, price):
    if side is Side.B: raise Missing
    return Line(side, price) if price == Decimal("1.05") else None
""")
        self.assertEqual(self.prove(self.project(self.flow))["rows"], 22)

    def test_a_typed_proof_is_reused_until_its_rule_or_source_changes(self):
        self.rule.write_text('flow name\nin s "a" "b"\nout y = s\n')
        self.app.write_text("def half(s):\n return s\n")
        flow = dict(self.flow, checkpoint=True)
        counts = lambda reply: tuple(reply["checkpoint"][k] for k in ("executed", "reused"))
        self.assertEqual(counts(self.prove(self.project(flow))), (1, 0))
        self.assertEqual(counts(self.prove(self.project(flow))), (0, 1))
        self.app.write_text("def half(s):\n return s.upper()\n")
        self.prove(self.project(flow), "fail")
        self.prove(self.project(flow), "fail")

    def test_jobs_share_a_slow_proof_with_the_serial_receipt(self):
        self.rule.write_text("flow slow\nin n 0..1499\nout y = n\n")
        self.app.write_text("import os, time\nopen(f'pid{os.getpid()}', 'w').close()\n"
                            "def half(n):\n time.sleep(0.002)\n return n\n")
        receipts = set()
        for jobs, shared in ((1, False), (4, True), (None, os.cpu_count() * 3 // 4 > 1)):  # It leaves a quarter of the processors.
            with self.subTest(jobs):
                flow = dict(self.flow) if jobs is None else dict(self.flow, jobs=jobs)
                report = self.prove(self.project(flow))["reports"]["F0"]
                pids = list(self.root.glob("pid*"))
                self.assertEqual(len(pids) > 1, shared)
                receipts.add((report["inputs"], report["observations"], report["executed"]))
                for path in pids:
                    path.unlink()
        self.assertEqual(len(receipts), 1)

    def test_invalid_jobs_are_refused(self):
        self.app.write_text("def half(n):\n return n\n")
        for jobs in (-1, 129, True, "2", 1.0):
            with self.subTest(jobs), self.assertRaises(ValueError):
                self.project(dict(self.flow, jobs=jobs))

    def test_the_launcher_counts_the_same_domain_as_the_engine(self):
        for source, rows in ((RULE.format(error="E"), 1206), ('flow x\nin s "a#b" "\\"" null {"k":[1, 2]}\nout y = s\n', 4),
                             ("flow x\nin a 100 6000 -5 # x\nout y = a + 1\n", 3), ("flow x\nin a 0..1\nin b 7\nout y = a + b\n", 2),
                             ("flow x\nin d -1.50..-1.00 # x\nin b bool\nout y = d\n", 102)):
            self.assertTrue(typed(source))
            self.assertEqual(proof_size(source), rows)
            self.rule.write_text(source)
            done = subprocess.run([ENGINE, "inspect", self.rule], capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse(typed("flow x\nin a 1..2 # \"text\" 1.5 null\nin b -5..100 7 9\nout y = a\n"))


SERVER = """import json, sqlite3, sys
from http.server import BaseHTTPRequestHandler, HTTPServer
db = sys.argv[1]
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *_): pass
    def reply(self, status, body):
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_POST(self):
        order = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        paid = order["amount"] >= 1.5
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO orders VALUES(?,?,?)", (order["name"], order["amount"], order["note"]))
        self.reply(201, '{"name": %s, "fee": %s, "paid": %s, "refund": null}' % (
            json.dumps(order["name"]), FEE, json.dumps(paid)))
server = HTTPServer(("127.0.0.1", 0), Handler)
print(f"http://127.0.0.1:{server.server_port}", flush=True)
server.serve_forever()
"""


class Http(Case):
    def test_response_and_committed_row_keep_their_types(self):
        self.rule.write_text("""flow order
in name "Zoë" "it's / 5%"
in amount 1.48..1.52
in note "x" null
out status = 201
out shown = name
out fee = 0.10
out paid bool = amount >= 1.5
out refund = null
out stored = name
out saved = amount
out noted = note
""")
        (self.root / "steps.json").write_text(json.dumps(dict(
            reuse=True, schema=["CREATE TABLE orders(name TEXT, amount REAL, note TEXT)"], reset=[["DELETE FROM orders"]],
            steps=[{"http": "POST /orders", "json": {"name": "$0", "amount": "$1", "note": "$2"},
                    "take": ["status", "/name", "/fee", "/paid", "/refund"]},
                   {"read": "SELECT name, amount, note FROM orders"}])))
        app = self.root / "server.py"
        flow = dict(worker=[sys.executable, "server.py", "{db}"], scenario="steps.json")
        for fee, status in (('"0.10"', "pass"), ('"0.1000000000000000055"', "fail")):
            with self.subTest(fee):
                app.write_text(SERVER.replace("FEE", fee))
                reply = self.prove(self.project(flow), status)
                if status == "pass":
                    self.assertEqual((reply["rows"], reply["checks"]), (20, 160))
                else:
                    first = reply["reports"]["F0"]["first"]
                    self.assertEqual((first["field"], str(first["values"]["actual"]["fee"])[:6]), ("fee", "0.1000"))
        app.write_text(SERVER.replace("FEE", '"0.10"').replace('order["note"]))', 'order["note"] or ""))'))
        self.assertEqual(self.first(self.project(flow))["field"], "noted")


if __name__ == "__main__":
    unittest.main()
