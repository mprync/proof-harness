"""Optional input directories. Rules never mention an application's file layout."""
import os
from pathlib import Path
import stat

from .manifest import require


def read(root, name, stamp):
    hook = isinstance(name, tuple)
    if hook:
        from .hook_sources import scope, source_file, source_folder
        source, suffix, *classpath = name
        folders, extra = scope(root, source, *classpath)
    else:
        require(not root.resolve().is_relative_to((root/name).resolve()), "source tree contains the manifest")
        folders, extra = (name,), ()
    files = {file: stamp(root / file) for file in extra}
    directories = {}
    pending = list(folders)
    while pending:
        parent = pending.pop()
        path = root / parent
        require(not path.is_symlink(), f"source tree symlink: {parent}")
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode), f"expected a source directory: {parent}")
        identity = (info.st_dev, info.st_ino)
        directories[parent] = identity if hook else (*identity, info.st_mtime_ns, info.st_ctime_ns)
        with os.scandir(path) as entries:
            for entry in entries:
                child = os.path.join(parent, entry.name) if parent != "." else entry.name
                if hook and not source_folder(suffix, entry.name):
                    continue
                require(not entry.is_symlink(), f"source tree symlink: {child}")
                if entry.is_dir(follow_symlinks=False):
                    require(entry.name not in (".git",".proof-harness"), f"exclude generated state: {child}")
                    pending.append(child)
                elif not hook or source_file(suffix, entry.name):
                    files[child] = stamp(entry.path)
    return files, directories, folders, extra


class SourceTrees:
    def __init__(self, root, flows, build_for):
        self.root = root
        self.members = {}
        self.hooks = {}
        self.builds = {}
        self.current = {}
        self.for_flow = {}
        for key, flow in flows.items():
            names = list(flow.get("trees", ()))
            if "hook" in flow:
                from .hook_sources import tag
                names.append(tag(flow["hook"]))
                self.hooks.setdefault(names[-1], []).append(key)
            for name in flow.get("trees", ()):
                self.members.setdefault(name, []).append(key)
            if key in build_for:
                self.builds.setdefault(build_for[key], set()).update(names)
        for key, flow in flows.items():
            self.for_flow[key] = self.builds[build_for[key]] if key in build_for else flow.get("trees", ())

    def matches(self, name):
        parents = [name, *map(str, Path(name).parents)]
        if Path(name).parts[0] == "..":
            parents.remove(".")  # A file beside the root is not below it.
        for parent in parents:
            yield from self.members.get(parent, ())
        if self.hooks:
            from .hook_sources import scope, source_file
            for tag, keys in self.hooks.items():
                source, suffix, *classpath = tag
                roots, extra = self.current[tag][2:] if tag in self.current else scope(self.root, source, *classpath)
                if name in extra or name in roots or (not roots.isdisjoint(parents) and
                                                      source_file(suffix, os.path.basename(name))):
                    yield from keys

    def scan(self, selected, stamp):
        active = {name for key in selected for name in self.for_flow[key]}
        new = {name: read(self.root, name, stamp) for name in sorted(active, key=str)}
        changed = {name for name in new if new[name] != self.current.get(name)}
        self.active = new
        self.current.update(new)
        self.files = {file for item in new.values() for file in item[0]}
        return changed

    def inputs(self, task):
        return {f for name in self.builds[task] for f in self.active[name][0]}

    def guard(self, stamp):
        for name, before in self.active.items():
            require(before == read(self.root, name, stamp), f"source tree changed during verification: {name}")
