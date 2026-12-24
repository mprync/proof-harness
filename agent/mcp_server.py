"""Optional MCP transport for one trusted Proof Harness project, or for a product whose tests move to rules."""
import argparse
from contextlib import ExitStack
from pathlib import Path
from runpy import run_path
from threading import Lock
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from .challenge import challenge as run_challenge
from .project import ERRORS, Project, close


class StrictServer(MCPServer):
    """The SDK drops extra arguments and coerces wrong ones. Here both are errors."""

    async def call_tool(self, name, arguments, context=None):
        for tool in await self.list_tools():
            if tool.name == name and arguments.keys() - tool.input_schema["properties"].keys():
                raise ToolError("unexpected tool arguments")
        self.refuse(name, arguments)
        return await super().call_tool(name, arguments, context)


class ProjectServer(StrictServer):
    def refuse(self, name, arguments):
        for key in ("summary", "exhaustive", "fresh"):
            if key in arguments and type(arguments[key]) is not bool:
                raise ToolError(f"{key} must be a boolean")
        if "paths" in arguments and (not isinstance(arguments["paths"], list)
                                     or not all(isinstance(p, str) for p in arguments["paths"])):
            raise ToolError("expected a list of changed paths")
        if any(key in arguments and not isinstance(arguments[key], str)
               for key in ("id", "path", "observation")):
            raise ToolError("expected string selectors")
        if name == "replay_failure" and (not isinstance(arguments.get("id"), str) or
                                         "budget" in arguments and type(arguments["budget"]) is not int):
            raise ToolError("expected a flow ID and optional integer budget")
        if name == "challenge" and any(type(value) is not int or value < 1 for value in arguments.values()):
            raise ToolError("limit and jobs must be positive integers")


def server_for(project: Project) -> MCPServer:
    server = ProjectServer("Proof Harness")
    lock = Lock()

    def dispatch(op, *, summary=False, **fields):
        if summary:
            fields["summary"] = True
        with lock:
            try:
                return project.dispatch({"op": op, **fields})
            except ERRORS as exc:
                raise ToolError(str(exc)) from exc

    @server.tool()
    def discover_rules(id: str | None = None, path: str | None = None) -> dict[str, Any]:
        """List flows. Optionally filter by a manifest-relative path or give one ID for observations."""
        selectors = {"id": id, "path": path}
        return dispatch("discover", **{k: v for k, v in selectors.items() if v is not None})

    @server.tool()
    def get_observation(id: str, observation: str) -> dict[str, Any]:
        """Read a named output with its required inputs and definitions."""
        return dispatch("get", id=id, observation=observation)

    @server.tool()
    def recheck(paths: list[str], summary: bool = False, exhaustive: bool = False) -> dict[str, Any]:
        """Sample changed paths. Set exhaustive for all combinations or summary to omit passing reports."""
        return dispatch("recheck", paths=paths, summary=summary, exhaustive=exhaustive)

    @server.tool()
    def check_all(summary: bool = False) -> dict[str, Any]:
        """Sample all flows and verify worker shutdown. A pass is not proof. Set summary to omit passing reports."""
        return dispatch("check", summary=summary)

    @server.tool()
    def prove(paths: list[str] | None = None, summary: bool = False, fresh: bool = False) -> dict[str, Any]:
        """Exhaust selected flows. Reuse matching project checkpoints unless fresh. Only a full pass is proof of all flows."""
        return dispatch("prove", summary=summary, fresh=fresh, **({} if paths is None else {"paths": paths}))

    @server.tool()
    def replay_failure(id: str, budget: int | None = None) -> dict[str, Any]:
        """Replay a failed ID from the last check_all or prove. Supply 1..4096 attempts to minimise it."""
        if budget is None:
            return dispatch("replay", id=id)
        return dispatch("replay", id=id, budget=budget)

    @server.tool()
    def challenge(limit: int = 200, jobs: int | None = None) -> dict[str, Any]:
        """Plant up to limit small bugs in private copies of the source. List survivors, which no rule noticed."""
        with lock:
            try:
                project.guard_manifest()
                return run_challenge(project.engine, project.manifest, project.manifest.read_bytes(), None, limit, jobs)
            except ERRORS as exc:
                raise ToolError(str(exc)) from exc

    return server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="the manifest, or with --adopt the folder of the product")
    parser.add_argument("--adopt", action="store_true", help="move the tests of a product to rules")
    parser.add_argument("--tests", nargs=argparse.REMAINDER, help="with --adopt, the command that runs the tests")
    args = parser.parse_args()
    if args.tests is not None and not (args.adopt and args.tests):
        parser.error("--tests needs --adopt and a command")
    launcher = Path(__file__).resolve().parents[1] / "ph"
    session_engine = run_path(str(launcher))["session_engine"]
    if args.adopt:
        from .adopt.server import server_for as adopt_server
        with session_engine() as engine:
            adopt_server(args.manifest.resolve(strict=True), engine, args.tests).run(transport="stdio")
        return
    with session_engine() as engine, ExitStack() as cleanup:
        project = Project(engine, args.manifest)
        try:
            server_for(project).run(transport="stdio")
        finally:
            for host in project.hosts.values():
                cleanup.callback(close, host)


if __name__ == "__main__":
    main()
