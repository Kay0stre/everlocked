#!/usr/bin/env python3
"""everlocked: did any of these git repositories EVER lock a bad package version?

Offline and read-only. Exit codes: 0 not found, 1 found, 2 incomplete or error.
"""
import argparse
import json
import os
import posixpath
import re
import subprocess
import sys
import unicodedata
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase

MAX_BLOB = 50 * 1024 * 1024
MAX_LIST = 5 * 1024 * 1024
SEARCH_DEPTH = 3
LABELS = {  # most urgent first
    "during-publish-window": "",
    "before-window": " (suspect a wrong clock or a rewritten date)",
    "undated": " (no commit date to compare)",
    "after-window": " (an install works only from a cache or mirror)"}
LIMITS = ("Locked is not proof of installed, and not found is not proof of safety. Git cannot show "
          "npx or pipx runs, installs that never reached a commit, or branches that were not fetched.")
MISSING = "content is missing from this clone"


class Problem(Exception):
    """Bad input or a failed git command: never a clean result."""


def clean(text, limit=300):
    """Make untrusted text safe to print: no control, bidi or escape characters."""
    safe = "".join("?" if unicodedata.category(c)[0] == "C" or c in "\u2028\u2029" else c
                   for c in text[:limit])
    return safe + ("..." if len(text) > limit else "")


# ---------------------------------------------------------------- advisory list

def pypi_name(name):
    return re.sub(r"[-_.]+", "-", name).lower()


def split_npm(spec):
    """'@scope/pkg@1.0.0' -> ('@scope/pkg', '1.0.0')."""
    at = spec.find("@", 1)
    return (spec, "") if at < 0 else (spec[:at], spec[at + 1:])


def parse_entry(text, ecosystem=None):
    """Turn one advisory entry into a set of (ecosystem, name, version).

    A prefix decides the ecosystem, then `==` or `@`; `ecosystem` is only for package,version.
    """
    body = text.strip(" \t`\"'")
    prefix = re.match(r"(npm|pypi):\s*", body, re.I)
    explicit = prefix[1].lower() if prefix else None
    body = body[prefix.end():] if prefix else body
    if "==" in body:
        name, _, versions = body.partition("==")
        ecosystem = explicit or "pypi"
    elif "@" in body[1:]:
        name, versions = split_npm(body)
        ecosystem = explicit or "npm"
    else:
        ecosystem = explicit or ecosystem
        name, _, versions = body.replace("\t", ",").partition(",")
        if not versions:
            raise Problem("expected name@version, name==version or package,version")
        if not ecosystem:
            raise Problem("package,version entries need --ecosystem npm or --ecosystem pypi")
    name = re.sub(r"\[.*\]$", "", name.strip(" \t`\"'"))
    name_rule, version_rule = {
        "npm": (r"(?:@[\w.~-]+/)?[\w.~-]+", r"\d+\.\d+\.\d+(?:[-+][\w.+-]+)?"),
        "pypi": (r"[\w.-]+", r"\d[\w.+!-]*")}[ecosystem]
    if not re.fullmatch(name_rule, name, re.A):
        raise Problem(f"not a valid {ecosystem} package name: {clean(name, 80)!r}")
    found = set()
    for piece in re.split(r",|\|\||\t", versions):
        version = re.sub(r"^[vV]", "", piece.strip(" `\"'="))
        if version and not re.fullmatch(version_rule, version, re.A):
            raise Problem(f"not an exact version: {clean(version, 80)!r}")
        if version:
            found.add((ecosystem, pypi_name(name) if ecosystem == "pypi" else name, version))
    if not found:
        raise Problem("no version given")
    return found


def parse_list(text, ecosystem=None):
    """Read a pasted advisory list. Every unreadable line is reported, none is skipped."""
    found, errors = set(), []
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"(^|\s)#.*", "", raw)
        line = re.sub(r"^\s*(?:[-*+\u2022]|\d+[.)])\s+", "", line).strip()
        if line and not re.fullmatch(r'"?(package|name)"?\s*[,\t]\s*"?versions?"?', line, re.I):
            try:
                found |= parse_entry(line, ecosystem)
            except Problem as exc:
                errors.append(f"\n  line {number}: {clean(raw.strip(), 100)!r}: {exc}")
    if errors:
        raise Problem("cannot read the list" + "".join(errors[:20]))
    return found


def parse_window(text):
    try:
        start, end = [datetime.fromisoformat(re.sub("[zZ]$", "+00:00", part.strip()))
                      for part in text.split("..")]
    except ValueError:
        raise Problem("--window must look like 2026-03-31T00:21Z..2026-03-31T03:15Z") from None
    if len(text.split("..")[1].strip()) == 10:  # a bare end date means the whole day
        end += timedelta(days=1, seconds=-1)
    start, end = [d if d.tzinfo else d.replace(tzinfo=timezone.utc) for d in (start, end)]
    if start > end:
        raise Problem("--window ends before it starts")
    return start, end


# --------------------------------------------------------------------- parsers
# Each fills `found` with (ecosystem, name, version); version None means "listed
# without an exact version". An exception becomes a warning in parse().

def exact(version):
    return version if isinstance(version, str) and version[:1].isdigit() else None


def parse_npm(text, found):
    doc = json.loads(text)
    if not {"packages", "dependencies", "lockfileVersion"} & doc.keys():
        raise ValueError("not an npm lockfile")
    for key, entry in doc.get("packages", {}).items():
        if "node_modules/" in key and not entry.get("link"):
            name = entry.get("name") or key.rsplit("node_modules/", 1)[1]
            found.add(("npm", str(name), exact(entry.get("version"))))
    stack = [doc.get("dependencies", {})]
    while stack:
        for name, entry in stack.pop().items():
            version = entry.get("version")
            if isinstance(version, str) and version.startswith("npm:"):
                name, version = split_npm(version[4:])
            found.add(("npm", name, exact(version)))
            stack.append(entry.get("dependencies", {}))


def yarn_names(key):
    """Package names behind one yarn.lock key, following npm: aliases."""
    name, wanted = split_npm(key)
    if wanted.startswith("npm:"):
        target, version = split_npm(wanted[4:])
        if version:
            return {target}
        if re.match(r"@|[A-Za-z]{2}", target):  # "npm:axios" is an alias, "npm:latest" a tag
            return {name, target}
    return {name} if "@" in key[1:] else set()


def parse_yarn(text, found):
    if text.strip() and "yarn lockfile v1" not in text and "__metadata:" not in text:
        raise ValueError("unknown yarn.lock layout")
    names = set()
    for line in text.split("\n") + ["end"]:
        version = re.match(r'  version:? "?([^"\s]+)', line)
        if version:
            found.update(("npm", name, exact(version[1])) for name in names)
            names = set()
        elif line[:1] not in ("", " ", "#", ":"):
            found.update(("npm", name, None) for name in names)  # previous entry had no version
            header = re.sub(r"^\? ", "", line).strip().rstrip(":")
            names = set().union(*(yarn_names(key.strip(' "')) for key in header.split(",")))


def parse_pnpm(text, found):
    if text.strip() and not re.search(r"^lockfileVersion:", text, re.M):
        raise ValueError("unknown pnpm-lock.yaml layout")
    section = ""
    for line in text.split("\n"):
        top = re.match(r"(\w+):", line)
        section = top[1] if top else section
        if section in ("packages", "snapshots") and re.match(r"  [^\s:#]", line):
            key = re.sub(r"^\? ", "", line.strip())
            quoted = re.match(r"(['\"])(.*?)\1", key)
            key = quoted[2] if quoted else re.split(r":(?:\s|$)", key, maxsplit=1)[0]
            match = (re.match(r"(?:[^/@]*/)?((?:@[^/@]+/)?[^/@]+)@([^(_]*)", key)  # name@1.0.0
                     or re.match(r"[^/@]*/((?:@[^/@]+/)?[^/@]+)/(\d[^(_/]*)", key))  # /name/1.0.0
            if match:
                found.add(("npm", match[1], exact(match[2])))


def parse_requirements(text, found):
    for line in text.replace("\\\n", " ").split("\n"):
        line = re.sub(r"(^|\s)#.*", "", line).strip()
        other = (re.match(r"(?:-r|-c|--requirement|--constraint)[\s=]*(\S+)", line)
                 or re.match(r"(?:-e\s+|--editable[\s=]+)?([\w+]+://\S+)", line))
        if other:  # a file or URL; the caller knows whether it is read too
            found.add(("include", other[1], None))
        elif re.match(r"[A-Za-z0-9]", line):
            name, rest = re.match(r"([\w.-]+)\s*(?:\[[^\]]*\])?(.*)", line).groups()
            rest = re.split(r";|\s--", rest, maxsplit=1)[0].strip(" \t()")
            pins = [re.fullmatch(r"\s*={2,3}\s*[vV]?([^\s*]+)\s*", part) for part in rest.split(",")]
            for version in [pin[1] for pin in pins if pin] or [None]:
                found.add(("pypi", pypi_name(name), version))


def parse_toml_lock(text, found):
    """poetry.lock and uv.lock: both are lists of [[package]] blocks."""
    if text.strip() and not re.search(r"^(\[\[package\]\]|(lock-version|version)\s*=)", text, re.M):
        raise ValueError("unknown lockfile layout")
    for block in re.split(r"^\[\[package\]\]", text, flags=re.M)[1:]:
        block = re.split(r"^\[", block, maxsplit=1, flags=re.M)[0]
        fields = dict(re.findall(r"""^(name|version)\s*=\s*["']([^"'\n]+)["']""", block, re.M))
        if "name" in fields:
            version = re.sub(r"^[vV]", "", fields.get("version", ""))
            found.add(("pypi", pypi_name(fields["name"]), version or None))


def parse(parser, data):
    """bytes -> (set of (ecosystem, name, version or None), list of warnings)."""
    found, warnings = set(), []
    try:
        utf16 = data[:2] in (b"\xff\xfe", b"\xfe\xff")  # PowerShell's `pip freeze > file`
        text = data.decode("utf-16" if utf16 else "utf-8-sig").replace("\r\n", "\n")
        if re.search(r"^(<{7}|>{7})( |$)", text, re.M):
            warnings.append("contains merge conflict markers")
        parser(text, found)
    except (ValueError, AttributeError, TypeError, RecursionError) as exc:
        warnings.append(f"cannot be parsed ({type(exc).__name__}: {clean(str(exc), 80)})")
    return found, warnings


FILES = {
    "package-lock.json": ("npm", parse_npm), "npm-shrinkwrap.json": ("npm", parse_npm),
    "yarn.lock": ("npm", parse_yarn), "pnpm-lock.yaml": ("npm", parse_pnpm),
    "poetry.lock": ("pypi", parse_toml_lock), "uv.lock": ("pypi", parse_toml_lock),
    "bun.lock": ("npm", "unread"), "bun.lockb": ("npm", "unread"),
    "Pipfile.lock": ("pypi", "unread"), "pdm.lock": ("pypi", "unread"),
    "package.json": ("npm", "manifest"), "Pipfile": ("pypi", "manifest"),
    "pyproject.toml": ("pypi", "manifest"), "setup.py": ("pypi", "manifest")}
REQUIREMENTS = ("*requirements*.txt", "*requirements*.lock", "*constraints*.txt")
PATHSPECS = [f":(top,glob)**/{name}" for name in (*FILES, *REQUIREMENTS, "requirements/*.txt")]
PATHSPECS.append(":(top,glob,exclude)**/node_modules/**")


def classify(path):
    """Path -> (ecosystem, parser or 'unread' or 'manifest'), or (None, None)."""
    *folders, base = path.split("/")
    if "node_modules" in folders:
        return None, None
    if (any(fnmatchcase(base, pattern) for pattern in REQUIREMENTS)
            or (folders[-1:] == ["requirements"] and base.endswith(".txt"))):
        return "pypi", parse_requirements
    return FILES.get(base, (None, None))


# ------------------------------------------------------------------------- git

# Options that stop a repository's own config from running programs or hiding history.
GIT = ["git", "--no-pager", "--no-replace-objects", "-c", "core.fsmonitor=false",
       "-c", "log.showRoot=true", "-c", "log.diffMerges=separate", "-c", "diff.relative=false"]
LOG = ["log", "--no-show-signature", "--no-color", "--no-ext-diff", "--no-textconv"]
ENV = {key: value for key, value in os.environ.items()
       if not key.startswith("GIT_") or key.startswith(("GIT_CONFIG", "GIT_EXEC_PATH"))}
ENV.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="none", GIT_OPTIONAL_LOCKS="0", LC_ALL="C")


def git(repo, *args, check=True):
    done = subprocess.run([*GIT, "-C", repo, *args], stdin=subprocess.DEVNULL, capture_output=True, env=ENV)
    if check and done.returncode:
        lines = done.stderr.decode("utf-8", "replace").strip().split("\n")
        reason = next((line for line in lines if line.startswith("fatal")), lines[0])
        raise Problem(f"git {args[0]} failed: {clean(reason)}")
    return os.fsdecode(done.stdout)


def when(stamp):
    try:
        return datetime.fromtimestamp(int(stamp), timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def iso(date):
    return date.isoformat().replace("+00:00", "Z") if date else None


def read_log(repo, extra):
    """Every commit that touched a watched file: {sha: commit with its changes per path}."""
    out = git(repo, *LOG, "--all", *extra, "--full-history", "-m", "--raw", "-z", "--no-renames",
              "--no-abbrev", "--encoding=UTF-8", "--format=%x01%H %P%n%at %ct%n%an%n%s", "--", *PATHSPECS)
    commits, commit, tokens = {}, None, iter(out.split("\0"))
    for token in tokens:
        token = token.lstrip("\n")
        if token.startswith("\x01"):  # a merge repeats its header once per differing parent
            ids, dates, author, subject, *rest = token[1:].split("\n", 4)
            sha, *parents = ids.split()
            authored, _, date = dates.partition(" ")
            commit = commits.setdefault(sha, {
                "sha": sha, "parents": parents, "authored": when(authored), "date": when(date),
                "author": clean(author, 80), "subject": clean(subject, 120), "changes": {}})
            token = rest[0].lstrip("\n") if rest else ""
        if token.startswith(":") and commit:
            old_mode, new_mode, old, new, _ = token[1:].split()
            change = commit["changes"].setdefault(next(tokens), {"olds": []})
            change["olds"].append(old if old_mode.startswith("100") else "")
            change["new"] = new if new_mode.startswith("100") else ""
            change["symlink"] = new_mode == "120000"
        elif token:
            raise Problem("git log printed something unexpected")
    return commits


def read_blobs(repo, ids):
    """Yield (id, bytes, '') or (id, None, reason) for each blob, one at a time."""
    proc = subprocess.Popen([*GIT, "-C", repo, "cat-file", "--batch"], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=ENV)
    try:
        for blob in ids:
            data, reason = None, MISSING
            try:
                proc.stdin.write(blob.encode() + b"\n")
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if header[1:2] == [b"blob"]:
                    size = int(header[2])
                    if size > MAX_BLOB:
                        reason = f"is larger than {MAX_BLOB} bytes and was not read"
                        for start in range(0, size + 1, 1 << 20):
                            proc.stdout.read(min(1 << 20, size + 1 - start))
                    else:
                        data = proc.stdout.read(size + 1)[:-1]
                        data = data if len(data) == size else None
            except OSError:  # git stopped: this blob and the rest count as missing
                pass
            yield blob, data, reason
    finally:
        proc.kill()
        proc.communicate()


def read_refs(repo):
    """Return (list of (name, commit id) for everything that is current, set of stash commits)."""
    stashes = git(repo, *LOG, "-g", "--format=%H", "refs/stash", "--", check=False).split()
    refs = [(f"stash@{{{number}}}", sha) for number, sha in enumerate(stashes)]
    out = git(repo, "for-each-ref", "--format=%(objectname) %(objecttype) %(*objectname) "
                                    "%(*objecttype) %(refname)")
    for line in out.split("\n")[:-1]:
        oid, kind, peeled, peeled_kind, name = line.split(" ", 4)
        if (peeled_kind or kind) in ("commit", "tag") and not (name == "refs/stash" and stashes):
            refs.append((short_ref(name), peeled or oid))
    head = git(repo, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False).strip()
    if head and head not in [oid for _, oid in refs]:
        refs.append(("HEAD (detached)", head))
    return refs, set(stashes)


def short_ref(name):
    return clean(re.sub(r"^refs/tags/", "tag ", re.sub(r"^refs/(heads|remotes)/", "", name)))


# ------------------------------------------------------------------- repo scan

class Scan:
    """One repository. `result` is the part of the report about it."""

    def __init__(self, path, wanted=frozenset(), window=None, reflog=False):
        self.path, self.wanted, self.window, self.reflog = path, wanted, window, reflog
        self.result = {"path": clean(path, 1000), "status": "INCOMPLETE", "findings": [], "problems": [],
                       "commits": 0, "blobs": 0, "working_tree_files": 0, "refs": 0}
        self.added, self.removed, self.current = [defaultdict(list) for _ in range(3)]

    def problem(self, text, fix):
        text = clean(text)
        for item in self.result["problems"]:
            if item["problem"] == text:
                item["count"] += 1
                return
        self.result["problems"].append({"problem": text, "fix": clean(fix), "count": 1})

    def run(self):
        try:
            self.load()
            self.compare_with_parents()
            self.read_current()
            for key in sorted({*self.added, *self.removed, *self.current}):
                self.result["findings"].append(self.finding(key))
        except Problem as exc:
            self.problem(str(exc), "repair or re-clone the repository, then scan it again")
        self.result["status"] = ("FOUND" if self.result["findings"] else
                                 "INCOMPLETE" if self.result["problems"] else "NOT FOUND")
        return self.result

    def load(self):
        """Read the log, list the files that matter and parse each distinct version once."""
        if git(self.path, "rev-parse", "--is-shallow-repository").strip() == "true":
            self.problem("shallow clone: older commits are absent", "git fetch --unshallow")
        self.refs, self.stashes = read_refs(self.path)
        self.walk = ["--all", *sorted(self.stashes)] + (["--reflog"] if self.reflog else [])
        self.commits = read_log(self.path, self.walk[1:])
        bare = git(self.path, "rev-parse", "--is-bare-repository").strip() == "true"
        self.files = [] if bare else sorted(set(git(
            self.path, "ls-files", "-z", "--cached", "--others", "--", *PATHSPECS).split("\0")))
        self.parsers, seen = {}, {"manifest": set(), "lock": set()}
        ecosystems = {eco for eco, _, _ in self.wanted}
        for name in sorted({p for c in self.commits.values() for p in c["changes"]} | set(self.files)):
            eco, parser = classify(name)
            if eco:
                seen["manifest" if parser == "manifest" else "lock"].add(eco)
            if eco in ecosystems and parser == "unread":
                self.problem(f"{name}: this lockfile format is not read", "check it with another tool")
            elif eco in ecosystems and parser != "manifest":
                self.parsers[name] = parser
        no_lock = (ecosystems & seen["manifest"]) - seen["lock"]
        for eco in sorted(no_lock):
            self.problem(f"{eco} project files but no {eco} lockfile, now or in history",
                         "check CI logs and registry proxy logs; git holds no record of versions")
        if not seen["lock"] and not no_lock:
            self.problem("no lockfile found", "check that this is the right repository, fully fetched")

        needed = defaultdict(set)
        for commit in self.commits.values():
            for name, change in commit["changes"].items():
                for blob in (change["new"], *change["olds"]):
                    if blob and name in self.parsers:
                        needed[blob].add(self.parsers[name])
        self.facts = {}  # (parser, blob) -> (wanted hits, notes, included files)
        for blob, data, reason in read_blobs(self.path, sorted(needed)):
            self.result["blobs"] += data is not None
            for parser in needed[blob]:
                self.facts[parser, blob] = (
                    (set(), [reason], []) if data is None else self.examine(parser, data))
        self.result.update(commits=len(self.commits), refs=len(self.refs))

    def examine(self, parser, data):
        found, notes = parse(parser, data)
        names = {(eco, name) for eco, name, _ in self.wanted}
        notes += sorted(f"lists {eco}:{name} without an exact version" for eco, name, version in found
                        if version is None and (eco, name) in names)
        return found & self.wanted, notes, sorted(name for eco, name, _ in found if eco == "include")

    def was_read(self, name, sha):
        """Is `name` a requirements file read from commit `sha`, or from the working tree if None?"""
        if self.parsers.get(name) is not parse_requirements:  # also any path outside the repository
            return False
        if sha:
            return git(self.path, "ls-tree", "--full-tree", "--", sha, name, check=False).startswith("100")
        full = os.path.join(self.path, name)
        return name in self.files and os.path.isfile(full) and not os.path.islink(full)

    def report_notes(self, name, notes, includes, fix, sha=None):
        for note in notes:
            self.problem(f"{name}: {note}", "scan a full clone instead (git clone --mirror URL)"
                         if note == MISSING else fix)
        for target in includes:
            real = posixpath.normpath(posixpath.join(posixpath.dirname(name), target))
            if "://" in target or not self.was_read(real, sha):
                self.problem(f"{name}: refers to {target}, which is not read", "check it by hand")

    def compare_with_parents(self):
        for sha, commit in self.commits.items():
            for name, change in commit["changes"].items():
                if name not in self.parsers:
                    continue
                parser, fix = self.parsers[name], f"look at it by hand: git show {sha[:12]}:{name}"
                if change["symlink"]:
                    self.problem(f"{name}: is a symbolic link and was not read", fix)
                new, notes, includes = self.facts.get((parser, change["new"]), (set(), [], []))
                self.report_notes(name, notes, includes, fix, sha)
                before = set().union(*(self.facts[parser, old][0] for old in change["olds"] if old))
                # Fewer entries than parents: one parent already had this exact file.
                if len(change["olds"]) >= len(commit["parents"]):
                    for hit in new - before:
                        self.added[name, hit].append(sha)
                if sha not in self.stashes:
                    for hit in before - new:
                        self.removed[name, hit].append(sha)

    def read_current(self):
        """Fill `current`: (path, hit) -> [(ref or 'working tree', commit id)]."""
        paths = sorted({name for name, _ in [*self.added, *self.removed]})
        for ref, oid in self.refs if paths else ():
            for row in git(self.path, "ls-tree", "-r", "-z", "--full-tree", "--", oid, *paths).split("\0"):
                meta, _, name = row.partition("\t")
                if name in self.parsers and meta.startswith("100"):
                    for hit in self.facts.get((self.parsers[name], meta.split()[2]), [()])[0]:
                        self.current[name, hit].append((ref, oid))
        for name in self.files:
            full, fix = os.path.join(self.path, name), "look at the file in the working tree by hand"
            if name not in self.parsers or not os.path.lexists(full):
                continue
            if os.path.islink(full) or not os.path.isfile(full) or os.path.getsize(full) > MAX_BLOB:
                self.problem(f"{name}: is a symbolic link, special or oversized file and was not read", fix)
                continue
            try:
                with open(full, "rb") as handle:
                    hits, notes, includes = self.examine(self.parsers[name], handle.read(MAX_BLOB))
            except OSError as exc:
                self.problem(f"{name}: cannot be read ({type(exc).__name__})", fix)
                continue
            self.result["working_tree_files"] += 1
            self.report_notes(name, notes, includes, fix)
            for hit in hits:
                self.current[name, hit].append(("working tree", ""))
        self.children = defaultdict(list)
        for line in git(self.path, "rev-list", *self.walk, "--parents").splitlines() if paths else ():
            sha, *parents = line.split()
            for parent in parents:
                self.children[parent].append(sha)

    def finding(self, key):
        def by_date(sha):
            return self.commits[sha]["date"] or datetime.max.replace(tzinfo=timezone.utc), sha

        def brief(sha):
            commit = self.commits[sha]
            return {"commit": sha, "date": iso(commit["date"]), "authored": iso(commit["authored"]),
                    "author": commit["author"], "subject": commit["subject"]}

        name, (eco, package, version) = key
        introduced, removals, current = [], set(self.removed.get(key, ())), self.current.get(key, [])
        for sha in sorted(self.added.get(key, ()), key=by_date):
            # Walk to descendants, stopping at the first removal on each line.
            seen, stack, ends = {sha}, [sha], []
            while stack:
                for child in self.children.get(stack.pop(), ()):
                    if child not in seen:
                        seen.add(child)
                        (ends if child in removals else stack).append(child)
            still = sorted({ref for ref, oid in current if oid in seen.difference(ends)})
            ends.sort(key=by_date)
            start, end = self.commits[sha]["date"], self.commits[ends[-1]]["date"] if ends else None
            refs = git(self.path, "for-each-ref", "--contains", sha, "--format=%(refname)").splitlines()
            introduced.append({
                **brief(sha), "refs": sorted(short_ref(ref) for ref in refs), "label": self.label(sha),
                "removed_by": [brief(end_sha) for end_sha in ends], "still_on": still,
                "exposed_until": "now" if still else iso(end),
                "exposed_for": str(end - start) if start and end and not still else None})
        labels = [item["label"] for item in introduced] or ["undated"]
        return {"package": f"{eco}:{package}{'==' if eco == 'pypi' else '@'}{version}",
                "path": clean(name, 1000), "introduced": introduced,
                "label": min(labels, key=list(LABELS).index) if self.window else None,
                "still_present_on": sorted({ref for ref, _ in current})}

    def label(self, sha):
        if not self.window:
            return None
        date, authored = self.commits[sha]["date"], self.commits[sha]["authored"]
        # A rebase moves the committer date, so the author date also counts.
        if any(self.window[0] <= d <= self.window[1] for d in (date, authored) if d):
            return "during-publish-window"
        return "undated" if not date else "before-window" if date < self.window[0] else "after-window"


def find_repos(start):
    """Return (repositories, unreadable folders) for one -C argument."""
    def is_repo(folder):
        bare = all(os.path.exists(os.path.join(folder, name)) for name in ("HEAD", "objects", "refs"))
        return bare or os.path.exists(os.path.join(folder, ".git"))

    repos, unreadable, level = [], [], [os.path.realpath(start)]
    for depth in range(SEARCH_DEPTH + 1):
        repos += filter(is_repo, level)
        below = []
        for folder in [] if depth == SEARCH_DEPTH else [f for f in level if not is_repo(f)]:
            try:
                below += sorted(entry.path for entry in os.scandir(folder)
                                if entry.is_dir(follow_symlinks=False) and entry.name != "node_modules")
            except OSError:
                unreadable.append(folder)
        level = below
    if not repos and not unreadable:  # perhaps a subfolder of a repository
        repos = git(start, "rev-parse", "--show-toplevel", check=False).splitlines()[:1]
    return repos, unreadable


# ---------------------------------------------------------------------- output

def plural(count, noun):
    return f"{count} {noun}{'' if count == 1 else 's'}"


def some(names):
    return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")


def print_finding(finding):
    def line(commit):
        return f"{commit['date']}  {commit['commit'][:12]}  {commit['author']}  {commit['subject']}"

    print(f"   file: {finding['path']}")
    for index, item in enumerate(finding["introduced"][:10]):
        print(f"   {'also' if index else 'first'} locked: {line(item)}")
        if item["label"]:
            print(f"     label: {item['label']}{LABELS[item['label']]}")
        print(f"     branches and tags: {some(item['refs']) or 'none (dropped commit or older stash)'}")
        for removal in item["removed_by"][:10]:
            print(f"     removed: {line(removal)}")
        until = (f"now, still on {some(item['still_on'])}" if item["still_on"] else
                 f"{item['exposed_until']} ({item['exposed_for']})" if item["removed_by"] else
                 "unknown, no removal commit was found")
        print(f"     exposure: {item['date']} to {until}")
    if len(finding["introduced"]) > 10:
        print(f"   {len(finding['introduced']) - 10} more introducing commits, see --json")
    if not finding["introduced"]:
        print("   first locked: not in any commit that was read")
    print(f"   still present on: {some(finding['still_present_on']) or 'nothing'}")
    print("   next step: search CI logs and developer machines for installs in the exposure period;\n"
          "              rotate every secret reachable from a machine that installed it")


def print_report(report):
    print(report["loaded"] + "\n")
    for repo in report["repos"]:
        parts = [plural(len(repo[key]), noun) for key, noun in
                 (("findings", "finding"), ("problems", "coverage problem")) if repo[key]]
        print(f"{repo['status']:<10}  {repo['path']}" + (f"  ({', '.join(parts)})" if parts else ""))
    findings = [(repo["path"], finding) for repo in report["repos"] for finding in repo["findings"]]
    findings.sort(key=lambda pair: list(LABELS).index(pair[1]["label"]) if pair[1]["label"] else 0)
    for number, (path, finding) in enumerate(findings, 1):
        print(f"\n{number}. {finding['package']} in {path}")
        print_finding(finding)
    total = report["totals"]
    print(f"\nCoverage\n  read: {plural(total['repos'], 'repo')}, {plural(total['refs'], 'ref')}, "
          f"{plural(total['commits'], 'commit')} touching dependency files, "
          f"{plural(total['blobs'], 'lockfile version')}, "
          f"{plural(total['working_tree_files'], 'working tree file')}")
    print(f"  problems: {total['problems'] or 'none'}")
    for repo in report["repos"]:
        for item in repo["problems"]:
            times = f" ({item['count']} times)" if item["count"] > 1 else ""
            print(f"    {repo['path']}: {item['problem']}{times}\n      fix: {item['fix']}")
    print(f"  limits: {report['limits']}")


# ---------------------------------------------------------------- command line

def load_wanted(args):
    wanted = set()
    for spec in args.spec:
        try:
            wanted |= parse_entry(spec, args.ecosystem)
        except Problem as exc:
            raise Problem(f"cannot read {clean(spec, 100)!r}: {exc}") from None
    if args.file:
        try:
            with sys.stdin.buffer if args.file == "-" else open(args.file, "rb") as handle:
                data = handle.read(MAX_LIST + 1)
            if len(data) > MAX_LIST:
                raise Problem(f"the list is larger than {MAX_LIST} bytes")
            wanted |= parse_list(data.decode("utf-8-sig"), args.ecosystem)
        except (OSError, UnicodeDecodeError) as exc:
            raise Problem(f"cannot read the list: {clean(str(exc))}") from None
    if not wanted:
        raise Problem("nothing to look for: give a SPEC such as npm:axios@1.14.1, or -f LIST")
    return wanted


def main():
    cli = argparse.ArgumentParser(
        prog="everlocked", description="Did any of these git repositories ever lock a bad version?",
        epilog="exit codes: 0 not found with full coverage, 1 found, 2 incomplete or error")
    cli.add_argument("spec", nargs="*", metavar="SPEC",
                     help="npm:axios@1.14.1 or pypi:litellm==1.82.8; NAME@1.0.0,1.0.1 lists several")
    cli.add_argument("-f", "--file", metavar="LIST", help="advisory list, one entry per line; - is stdin")
    cli.add_argument("--ecosystem", choices=("npm", "pypi"), help="ecosystem of package,version entries")
    cli.add_argument("-C", dest="paths", action="append", metavar="PATH",
                     help="repository, or folder of repositories; repeatable (default: .)")
    cli.add_argument("--window", metavar="START..END", help="publication window, ISO 8601 UTC")
    cli.add_argument("--reflog", action="store_true", help="also read commits kept only by the reflog")
    cli.add_argument("--json", action="store_true", help="print the report as JSON")
    args = cli.parse_intermixed_args()
    sys.stdout.reconfigure(errors="backslashreplace")
    try:
        git(".", "--version")
        wanted = load_wanted(args)
        window = parse_window(args.window) if args.window else None
    except (Problem, FileNotFoundError) as exc:
        reason = exc if isinstance(exc, Problem) else "the git command was not found"
        print(f"everlocked: error: {reason}", file=sys.stderr)
        return 2

    scans = {}  # by path, so that overlapping -C arguments count once
    for start in args.paths or ["."]:
        found, unreadable = find_repos(start)
        for path in found:
            if path not in scans:
                scans[path] = Scan(path, wanted, window, args.reflog).run()
        for path in unreadable or ([] if found else [start]):
            scan = Scan(path)
            scan.problem("cannot read this folder" if unreadable else
                         f"no git repository within {SEARCH_DEPTH} levels", "check the -C path")
            scans.setdefault(path, scan.result)

    repos = list(scans.values())
    statuses = {repo["status"] for repo in repos}
    code = 1 if "FOUND" in statuses else 2 if "INCOMPLETE" in statuses else 0
    npm = sum(eco == "npm" for eco, _, _ in wanted)
    totals = {key: sum(repo[key] for repo in repos)
              for key in ("refs", "commits", "blobs", "working_tree_files")}
    totals.update(repos=len(repos), problems=sum(len(repo["problems"]) for repo in repos))
    report = {"loaded": f"Loaded {plural(len(wanted), 'version')} of "
                        f"{plural(len({item[:2] for item in wanted}), 'package')} "
                        f"(npm {npm}, pypi {len(wanted) - npm})",
              "wanted": [dict(zip(("ecosystem", "name", "version"), item)) for item in sorted(wanted)],
              "window": [iso(date) for date in window] if window else None,
              "repos": repos, "totals": totals, "limits": LIMITS, "exit_code": code}
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print_report(report)
    return code


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Exception, KeyboardInterrupt) as error:  # a crash must not exit 1, which means "found"
        print(f"everlocked: stopped early: {type(error).__name__}: {clean(str(error))}", file=sys.stderr)
        sys.exit(2)
