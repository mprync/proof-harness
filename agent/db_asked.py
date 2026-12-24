"""What a stored pass cannot notice: that the application asked its database server for the time, for random numbers, for a
file of the server, for what the server is doing or for another database. The result names each of them.

A relay stands between the application and the server and passes every byte on unchanged. It only reads along."""
from contextlib import closing
from functools import lru_cache, partial
import re

if __package__:
    from .db_unread import reads, texts
    from .db_wire import DatabaseError
    from .outside import note
    from .together import UNREADABLE, Proxy
else:
    from db_unread import reads, texts
    from db_wire import DatabaseError
    from outside import note
    from together import UNREADABLE, Proxy

SHOWN = 5  # Names of one kind in a result.
CALL = r"""(?<![\w$#@])(?:%s)\s*\("""
WORD = r"""(?<![\w$#@."`\[])(?:%s)(?![\w$#@"`\]])"""
SAID = {
    "clock": "|".join((
        CALL % r"now|(?:clock|statement|transaction|cluster_logical|follower_read)_timestamp|timeofday|sysdate|getdate|getutcdate"
               r"|sys(?:utc)?datetime(?:offset)?|curdate|curtime",
        r"\b(?:unix_timestamp\s*\(\s*\)|age\s*\([^,()]*\))",
        WORD % r"current_(?:timestamp|date|time)|localtime(?:stamp)?|sysdate|systimestamp|utc_(?:timestamp|date|time)",
        r"\b(?:date|timestamp|timestamptz|time\s+zone)\s*'(?:now|today|tomorrow|yesterday)'|'(?:now|today|tomorrow|yesterday)'\s*::")),
    "random numbers": "|".join((
        CALL % r"rand|random|random_normal|random_bytes|gen_random_\w+|uuid_generate_\w+|uuidv[47]|uuid_short|newid|newsequentialid"
               r"|crypt_gen_random|sys_guid|gen_salt|(?:gen_random_)?ulid|unique_rowid",
        r"\buuid\s*\(\s*\)|\bdbms_random\b|\btablesample\b")),
    "files": "|".join((
        CALL % r"pg_read_\w+|pg_stat_file|pg_ls_\w+|lo_import|load_file|openrowset|bfilename",
        r"\bcopy\s[^;]*?\bfrom\s+(?:program\s+)?'|\bload\s+(?:data|xml)\s+(?!(?:low_priority\s+|concurrent\s+)?local\b)|\bbulk\s+insert\b")),
    "load": r"\bpg_stat_(?!file)\w+|\bpg_locks\b|\bperformance_schema\s*\.|\bprocesslist\b|\bsys\s*\.\s*dm_\w+|\bg?v\$\w+",
    "links to other servers": r"\bdblink\w*|\bopen(?:query|datasource)\b|\bforeign\s+table\b|\bengine\s*=\s*'?federated\b",
}
SAID = {what: re.compile(pattern) for what, pattern in SAID.items()}
# A name before a dot, where a statement names a table, and the database that it changes to.
PLACES = re.compile(r"""(?:\b(?:from|join|into|update|table|exec|execute|call)\s+|,\s*)(?:[\[`"]([^\]`"]+)[\]`"]|([\w$#@-]+))\s*\."""
                    r"""|^\s*use\s+[\[`"]?([^\]`";]+)""")
ENCRYPTED = b"\x16\x03"  # The first bytes of a TLS connection.


@lru_cache(4096)
def read(text):
    """What a text asks for, as (what, by which name), and the names that may be those of databases."""
    text = text.lower()
    return ({(what, re.sub(r"\s+", " ", match[0].strip(" \t\r\n("))[:40]) for what, pattern in SAID.items() for match in pattern.finditer(text)},
            {name.strip() for match in PLACES.finditer(text) for name in match.groups() if name})


class Asked:
    """Collects what the application and its scenario say to one database."""

    def __init__(self, database, texts=()):
        self.database, self.found, self.places = database, set(), set()
        self.unread = False
        self.strange = set()  # Connections that never named the database of the scenario.
        for text in texts:
            self.saw(text)

    def saw(self, text, but=None):
        found, places = read(text)
        self.found |= {(what, name) for what, name in found if what != but}
        self.places |= places

    def others(self):
        """The other databases of the server that a statement names. Some servers do not let one do so."""
        query = getattr(self.database.setup, "OTHERS", None)
        if not query or not self.places:
            return []
        names = {name.lower() for name, in self.database.ask(lambda server: server.query(query))}
        return sorted((names - {self.database.name.lower()}) & self.places)

    def heard(self):
        if hasattr(self.database.setup, "heard"):
            try:
                return self.database.ask(lambda server: server.heard())
            except (DatabaseError, LookupError, TypeError, OSError):
                pass  # This user may not read it.

    def tell(self):
        """Say it in the result. A stored pass says it again."""
        if self.unread and (heard := self.heard()):
            self.unread = False
            for text in heard:
                self.saw(text, but="load")  # Proof Harness itself asks which transactions are open.
        found = []
        for what in SAID:
            if names := sorted(name for kind, name in self.found if kind == what):
                found.append(f"its {what} ({', '.join(names[:SHOWN])})")
        try:
            others = self.others()
        except (DatabaseError, LookupError, TypeError, OSError):
            others = ["Proof Harness could not list them"]
        if others or self.strange:
            found.append("another database" + (f" ({', '.join(others[:SHOWN])})" if others else ""))
        if found:
            note(f"the server was asked for {', '.join(found)}. A stored pass does not notice a change there: use --fresh, "
                 "or no checkpoint, if it can change an answer", stored=True)
        if self.unread:
            note("Proof Harness could not read what the application asks its server. A stored pass does not notice a change of the "
                 "server's clock, random numbers, files or other databases", stored=True)


class Relay(Proxy):
    """Passes everything on as it comes, and tells `asked` what the application said."""

    def __init__(self, address, database, asked):
        super().__init__(address, database)
        self.asked, name = asked, database.name.lower()
        self.names = name.encode(), name.encode("utf-16-le")

    def close(self):
        super().close()
        self.asked.tell()

    def requests(self, link, data):
        with self.turn:
            self.listen(link, data)
            if data[:2] == ENCRYPTED and not link.reader.ready:
                link.blind = self.asked.unread = True
            self.follow(link, partial(self.look, link), data)
        link.server.sendall(data)

    def answers(self, link, data):
        with self.turn:
            self.listen(link, data)
            self.follow(link, link.reader.answer, data)
        link.client.sendall(data)

    def listen(self, link, data):
        if not link.named and any(name in data.lower() for name in self.names):
            link.named = True
            self.asked.strange.discard(link)

    def follow(self, link, read, data):
        if link.blind:
            return
        try:
            read(data)
        except UNREADABLE:
            link.blind = self.asked.unread = True

    def look(self, link, data):
        link.reader.intercept(data)
        link.reader.harmless(data)  # Some readers have to know what was asked to read the answer.
        if link.reader.ready:
            for texts in link.reader.texts(data):  # Not of an encrypted connection, whose database has no readable name either.
                for text in texts:
                    self.asked.saw(text)
            if not link.named:
                self.asked.strange.add(link)


def listen(cleanup, address, database, plan):
    """The relay for a scenario whose pass may be stored. Without one, or where it cannot read, the result says so."""
    asked = Asked(database, texts([database.scripts, plan.get("reset", []), reads(plan)]))
    if address.client.Order and address.host and address.loopback() and not address.tls.startswith("verify"):
        return cleanup.enter_context(closing(Relay(address, database, asked)))
    asked.unread = True
    cleanup.callback(asked.tell)
