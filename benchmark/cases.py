"""Read the cases under benchmark/cases and judge what their runs reply."""
import json
from time import monotonic

FIELDS = {"covers", "needs", "memory", "cores", "seconds", "parts", "folder", "inputs", "build", "server", "runs"}
SERVER = {"port", "env", "address", "args", "ready", "variable"}
RUN = {"name", "command", "env", "edit", "lines", "expect", "because"}
FOLDER = "benchmark/cases"
CODES = {"pass": 0, "fail": 1, "error": 2}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def names(snapshot, folder):
    """The cases in one folder of cases. Files directly inside it belong to no case."""
    return sorted({f[len(folder) + 1:].split("/")[0] for f in snapshot.files
                   if f.startswith(folder + "/") and "/" in f[len(folder) + 1:]})


def text(value):
    return isinstance(value, str) and bool(value.strip())


def texts(value):
    return isinstance(value, list) and all(map(text, value))


def load(source, known):
    """Read one case.json, and refuse a case that could not notice a broken application."""
    case = json.loads(source, object_pairs_hook=unique)
    require(isinstance(case, dict) and case.keys() <= FIELDS, "a case accepts only " + ", ".join(sorted(FIELDS)))
    require(text(case.get("covers")), "covers must say what the case shows")
    for key in ("needs", "inputs"):
        require(texts(case.setdefault(key, [])), f"{key} must be a list of names")
    for need in case["needs"]:
        require(known(need), f"unknown need {need}")
    require(sum(need.startswith("docker:") for need in case["needs"]) <= 1, "a case has at most one server")
    for key in ("memory", "cores", "seconds", "parts"):
        require(type(case.get(key, 1)) is int and case.get(key, 1) > 0, f"{key} must be a whole number")
    require(text(case.get("folder", ".")), "folder must name the folder in which the runs start")
    require("build" not in case or texts(case["build"]) and case["build"], "build must be a program and its arguments")
    require(isinstance(case.get("server", {}), dict) and case.get("server", {}).keys() <= SERVER,
            "server accepts only " + ", ".join(sorted(SERVER)))
    runs = case.get("runs")
    require(isinstance(runs, list) and runs and all(isinstance(run, dict) for run in runs), "runs must be a list")
    for run in runs:
        check(run)
    require(len({run["name"] for run in runs}) == len(runs), "every run needs its own name")
    require(case.get("parts", 1) <= len(runs), "a case has no more parts than runs")
    correct = [run for run in runs if run["expect"]["status"] == "pass" and not planted(run)]
    require(correct, "the case has no run of the correct application")
    require(any(planted(run) and run["expect"]["status"] != "pass" for run in runs), "the case has no planted fault")
    return case


def unique(pairs):
    found = dict(pairs)
    require(len(found) == len(pairs), "a key appears twice")
    return found


def planted(run):
    return bool(run.get("env") or run.get("edit"))


def check(run):
    require(run.keys() <= RUN, "a run accepts only " + ", ".join(sorted(RUN)))
    require(text(run.get("name")), "every run needs a name")
    name = run["name"]
    require(texts(run.get("command")) and run["command"], f"{name}: command must list Proof Harness's arguments")
    env, edit = run.get("env", {}), run.get("edit", {})
    require(isinstance(env, dict) and all(isinstance(v, str) for v in env.values()), f"{name}: env must hold text")
    require(isinstance(edit, dict) and all(
        isinstance(v, list) and list(map(type, v)) == [str, str] and v[0] not in ("", v[1]) for v in edit.values()),
            f"{name}: edit must give each file the text to find and its replacement")
    require(isinstance(run.get("lines", []), list), f"{name}: lines must be a list of requests")
    expect, because = run.get("expect"), run.get("because")
    require(isinstance(expect, dict) and expect.get("status") in (*CODES, "partial"), f"{name}: expect needs a status")
    if expect["status"] in ("fail", "error"):
        require(text(because) or texts(because) and because, f"{name}: because must name the observation or the reason")
    else:
        require(because is None, f"{name}: a run that passes has no because")


def differs(expected, actual, path=""):
    """The first named field that is not as expected. A mapping compares only the fields it names."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key, value in expected.items():
            here = f"{path}.{key}" if path else key
            if key not in actual:
                return f"the reply has no {here}"
            if found := differs(value, actual[key], here):
                return found
        return None
    if type(expected) is type(actual) and expected == actual:
        return None
    return f"{path} is {json.dumps(actual)[:200]} instead of {json.dumps(expected)[:200]}"


def causes(reply):
    """What each unsuccessful rule gives as its reason: the observation's name, what it says and how the callers met."""
    reports = reply.get("reports")
    found = []
    for report in reports.values() if isinstance(reports, dict) else ():
        if isinstance(report, dict) and report.get("status") in ("fail", "error"):
            first = report.get("first") or {}
            shown = (first.get("values") or {}).get("actual", first.get("actual"))
            said = [first.get("field"), first.get("action"), json.dumps(shown), first.get("order"), report.get("reason")]
            found.append([str(part) for part in said if part not in (None, "null")])
    if not found:
        found.append([str(reply["reason"])] if "reason" in reply else [json.dumps(reply)])
    return found


def judge(run, code, output):
    """Why this run is not as the case says, or None when it is."""
    lines = output.strip().splitlines()
    try:
        reply = json.loads(lines[-1])
        assert isinstance(reply, dict)
    except (IndexError, ValueError, AssertionError):
        return f"exit {code} without a JSON reply"
    expect = dict(run["expect"])
    if expect["status"] == "pass" and "survived" not in reply:
        # A sample in place of a proof is a downgrade unless the case names it.
        expect.setdefault("coverage", "exhaustive")
    if found := differs(expect, reply):
        said = "; ".join(cause[-1] for cause in causes(reply)) if reply.get("status") in ("fail", "error") else ""
        return found + (f": {said[:300]}" if said else "")
    if "lines" not in run and code != CODES.get(expect["status"], 0):
        return f"exit {code} with status {expect['status']}"
    if because := run.get("because"):
        because = [because] if isinstance(because, str) else because
        for cause in causes(reply):
            if not any(reason == part or reason in part for reason in because for part in cause):
                return f"it failed for another reason: {'; '.join(cause)[:300]}"
        said = [part for cause in causes(reply) for part in cause]
        for reason in because:
            if not any(reason in part for part in said):
                return f"no rule failed because of {reason}"
    return None


def runs(case, folder):
    """The work of one case, in a place that has a project folder, a launcher, the address of a server and a way to run."""
    def work(place):
        took = {}
        for run in case["runs"]:
            started = monotonic()
            env = dict(run.get("env", {}))
            if place.server:
                env[case.get("server", {}).get("variable", "PROOF_HARNESS_SERVER")] = place.server
            before = {}
            for name, (find, replace) in run.get("edit", {}).items():
                path = (place.project / folder / name).resolve()
                if not path.is_relative_to(place.project) or not path.is_file():
                    return dict(status="error", reason=f"{run['name']}: {name} is not among the case's files")
                source = path.read_text()
                if source.count(find) != 1:
                    return dict(status="error", reason=f"{run['name']}: {name} holds {source.count(find)} places to plant the fault")
                before[path] = source
                path.write_text(source.replace(find, replace))
            lines = "".join(json.dumps(line) + "\n" for line in run.get("lines", []))
            if "build" in case:
                code, out, err = place.run(case["build"], cwd=place.project / folder, env=env | {"PROOF_HARNESS": str(place.launcher)},
                                           within=case.get("seconds", 300))
                if code:
                    return dict(status="error", reason=f"{run['name']}: the application does not build", output=out + err)
            code, out, err = place.run([place.launcher, *run["command"]], cwd=place.project / folder, env=env,
                                       within=case.get("seconds", 300), input=lines)
            for path, source in before.items():
                path.write_text(source)
            if reason := judge(run, code, out):
                return dict(status="fail", reason=f"{run['name']}: {reason}", output=out[-4000:] + err)
            took[run["name"]] = round(monotonic() - started, 2)
        faults = sum(map(planted, case["runs"]))
        return dict(status="pass", counts=f"{len(took)} runs, {faults} planted", runs=took)
    return work
