"""The adopt commands as MCP tools. The person who starts the server chooses the product and the command of its tests."""
import os
from pathlib import Path
from threading import Lock
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from ..mcp_server import StrictServer
from ..project import ERRORS
from .adoption import Adoption

NUMBERS = {"jobs"}
INSTRUCTIONS = """Move the tests of a product to rules, one piece at a time.
1. adopt_plan once, then adopt_next with a name of your own. The reply holds all that the piece needs.
2. Write the rule and, if it needs one, its adapter in the proofs folder. Take expected values from the tests, a document or a person, never from the source, and name them in `# source:` lines. Never change the product or its tests.
3. adopt_check with the parts that the reply's `then` names. If it is refused, read `why`, `reason` and `missed`, improve the rule and check again.
4. If a test, a document and the product do not agree, adopt_question. If the piece cannot be called at all, adopt_leave.
5. When adopt_next has no piece left, adopt_tests lists the tests that can go and makes pieces of what is still missing."""


class AdoptServer(StrictServer):
    def refuse(self, name, arguments):
        for key, value in arguments.items():
            if key in NUMBERS and (type(value) is not int or not 1 <= value <= 99):
                raise ToolError(f"{key} must be a number from 1 to 99")
            if key not in NUMBERS and not isinstance(value, str):
                raise ToolError(f"{key} must be a string")


def server_for(folder: Path, engine: str, command: list[str] | None) -> AdoptServer:
    server = AdoptServer("Proof Harness adopt", instructions=INSTRUCTIONS)
    lock = Lock()
    os.chdir(folder)  # The names of rules and of what they call count from the product.

    def work(act, jobs=1):
        with lock:
            try:
                with Adoption(folder, engine, jobs) as adoption:
                    return act(adoption)
            except ERRORS as exc:
                raise ToolError(str(exc)) from exc

    @server.tool()
    def adopt_plan(jobs: int = 2) -> dict[str, Any]:
        """Run the product's tests, and cut the product into pieces. Run it again after the product changed: accepted work stays."""
        return work(lambda a: a.begin(command), jobs)

    @server.tool()
    def adopt_next(agent: str, piece: str | None = None) -> dict[str, Any]:
        """Claim one piece under your own name, and get its source, its tests, their recorded calls and an example of a rule."""
        return work(lambda a: a.next(agent, piece))

    @server.tool()
    def adopt_check(piece: str, agent: str, rule: str, call: str | None = None, hook: str | None = None, jobs: int = 2) -> dict[str, Any]:
        """Judge the rule for a piece that you hold. `rule` is its file. `call` or `hook` is the FILE:FUNCTION that it runs."""
        if call and hook:
            raise ToolError("give call or hook, not both")
        target = ["--call", call] if call else ["--hook", hook] if hook else []
        return work(lambda a: a.check(piece, agent, [rule, *target]), jobs)

    @server.tool()
    def adopt_recheck(jobs: int = 2) -> dict[str, Any]:
        """Judge every accepted rule again whose verdict is out of date."""
        return work(lambda a: a.recheck(), jobs)

    @server.tool()
    def adopt_question(piece: str, agent: str, text: str) -> dict[str, Any]:
        """Stop a piece until a person answers, because its test, a document and the product do not agree."""
        return work(lambda a: a.ask(piece, agent, text))

    @server.tool()
    def adopt_leave(piece: str, agent: str, reason: str) -> dict[str, Any]:
        """Give up a piece that cannot move. Its tests stay."""
        return work(lambda a: a.leave(piece, agent, reason))

    @server.tool()
    def adopt_tests(jobs: int = 2) -> dict[str, Any]:
        """List the tests that can go, because accepted rules notice every planted bug that they notice, and those that stay. `instead` has the commands that take their place."""
        return work(lambda a: a.tests(), jobs)

    @server.tool()
    def adopt_status() -> dict[str, Any]:
        """Say what is done, held, asked and left."""
        return work(lambda a: a.status())

    return server
