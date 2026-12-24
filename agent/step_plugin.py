"""A step that a plugin performs. It says what it saw, and `take` and the rule decide what that is worth."""
from functools import cache

if __package__:
    from . import plugins, steps
    from .manifest import require
    from .observe import look, resolve, same, settle
    from .outside import note, tell
    from .plugged import Direct, Seen, converse
else:
    import plugins
    import steps
    from manifest import require
    from observe import look, resolve, same, settle
    from outside import note, tell
    from plugged import Direct, Seen, converse


class Step(steps.Kind):
    """`name` is the word in the scenario. The process of the plugin stays for the whole run and is told of each case."""

    def __init__(self, settings, world):
        super().__init__(settings, world)
        require(not (self.app and world.timed), f"a {self.name} step cannot be used with a clock, because Proof Harness cannot see "
                                                "that the program it starts got it")
        self.talk, self.begun, self.seen = converse(self.plugin, "step"), False, {}
        if not self.looks:
            note(f"what a {self.name} step saw was not looked at again at the end of the case")

    @classmethod
    def check(cls, settings):
        known = cls.plugin.parts["step"].get("settings", [])
        require(isinstance(settings, dict) and settings.keys() <= set(known),
                f"{cls.name} accepts only the settings {', '.join(known)}" if known else f"{cls.name} has no settings")

    def changes(self, step):
        return not self.reads

    def begin(self):
        world, app = self.world, None
        if self.app:
            start = world.start(world.app(), world.environment(), world.folder.path)
            app = {"args": list(map(str, start["args"])), "env": start["env"]}
            if isinstance(self.talk, Direct):
                tell(pid=0, program=world.argv[0])  # Only the program of a plugin in its own process is seen to start it.
        self.talk.ask("begin", kind=self.name, settings=resolve(self.settings, world.inputs, {}), dir=str(world.folder.path),
                      url=f"http://127.0.0.1:{world.port}" if self.serves else None, app=app)
        self.begun = True

    def step(self, step, inputs, replies):
        require(step.keys() <= {self.name, "take", "until", "within", *self.fields}, f"unknown field in {self.name} step")
        require("until" not in step or self.looks, f"a {self.name} step cannot wait with until, because its plugin cannot look again")
        take = step.get("take", self.usual)
        require(isinstance(take, list) and take, f"{self.name} step needs observations")
        if not self.begun:
            self.begin()
        asked = resolve({name: value for name, value in step.items() if name not in ("take", "until", "within")}, inputs, replies)
        source = Seen(self.talk.ask("act", step=asked))
        if "until" in step:
            source = settle(step, inputs, replies, lambda: self.look(asked))
        if self.looks:
            self.seen[repr(asked)] = asked, source.answer
        return [look(source, key) for key in take]

    def look(self, asked):
        return Seen(self.talk.ask("look", step=asked))

    def forget(self, _=False):
        self.seen.clear()

    def finish(self, again=False):
        if self.serves:  # Once the application has stopped, there is nothing left to look at.
            self.again()

    def settled(self):
        self.again()
        if self.begun:
            self.begun = False
            self.talk.ask("end")

    def again(self):
        seen, self.seen = self.seen, {}
        for asked, answer in seen.values():
            now = self.look(asked).answer
            require(now.keys() == answer.keys() and all(same(now[key], answer[key]) for key in now),
                    f"{self.shown(asked)} changed after the last observation")

    def shown(self, asked):
        return asked[self.name] if isinstance(asked[self.name], str) else f"what the {self.name} step saw"

    def close(self):
        self.talk.close()


@cache
def made(plugin, name):
    part = plugin.parts["step"]
    return type(name, (Step,), {
        "plugin": plugin, "name": name, "fields": tuple(part.get("fields", ())), "usual": part.get("take", [""]),
        "serves": "url" in part.get("needs", ()), "app": "app" in part.get("needs", ()),
        "looks": plugin.can("step", "look"), "reads": plugin.can("step", "reads")})


def __getattr__(name):
    """The class behind the word of a step, which `steps` asks for."""
    plugin = plugins.owner("step", name)
    if not plugin:
        raise AttributeError(name)
    return made(plugin, name)
