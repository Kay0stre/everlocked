"""Offline tests: temporary git repositories with fixed dates, and the real command line."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "everlocked.py")
sys.path.insert(0, ROOT)
import everlocked  # noqa: E402

BAD, GOOD = "1.14.1", "1.14.0"
SPEC = "npm:axios@" + BAD
WINDOW = "2026-03-31T00:21Z..2026-03-31T03:15Z"
DURING, LATER = "2026-03-31T01:05:00+00:00", "2026-03-31T09:40:00+00:00"
EARLIER = "2026-03-01T10:00:00+00:00"


def npm_lock(version, name="axios"):
    packages = {"": {"name": "shop"}, "node_modules/" + name: {"version": version}}
    return json.dumps({"name": "shop", "lockfileVersion": 3, "packages": packages}, indent=2) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.root = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            HOME=self.root, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
            GIT_AUTHOR_NAME="Ana Example", GIT_COMMITTER_NAME="Ana Example",
            GIT_AUTHOR_EMAIL="ana@" + "example.com", GIT_COMMITTER_EMAIL="ana@" + "example.com",
            GIT_CEILING_DIRECTORIES=self.root)

    def git(self, repo, *args, date=EARLIER):
        env = dict(self.env, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
        done = subprocess.run(["git", "-C", repo, *args], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def repo(self, name="shop"):
        path = os.path.join(self.root, name)
        os.makedirs(path)
        self.git(path, "init", "-q")
        self.git(path, "symbolic-ref", "HEAD", "refs/heads/main")
        return path

    def write(self, repo, name, content):
        full = os.path.join(repo, name)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as handle:
            handle.write(content if isinstance(content, bytes) else content.encode())

    def commit(self, repo, message, files=None, date=EARLIER):
        for name, content in (files or {}).items():
            self.write(repo, name, content)
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message, date=date)
        return self.git(repo, "rev-parse", "HEAD")

    def run_tool(self, *args, code=None, stdin=""):
        done = subprocess.run([sys.executable, TOOL, *args], env=self.env, cwd=self.root,
                              input=stdin, capture_output=True, text=True, encoding="utf-8")
        self.assertNotIn("Traceback", done.stderr)
        if code is not None:
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done

    def report(self, *args, code=1):
        return json.loads(self.run_tool("--json", *args, code=code).stdout)

    def only_finding(self, repo, *args):
        findings = self.report(SPEC, "-C", repo, *args)["repos"][0]["findings"]
        self.assertEqual(len(findings), 1, findings)
        return findings[0]

    def problems(self, repo, spec=SPEC, code=2):
        found = self.report(spec, "-C", repo, code=code)["repos"][0]["problems"]
        return " | ".join(item["problem"] + " -> " + item["fix"] for item in found)


class History(Base):
    def test_add_then_remove(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        bad = self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, DURING)
        fix = self.commit(repo, "Pin", {"package-lock.json": npm_lock(GOOD)}, LATER)
        finding = self.only_finding(repo)
        self.assertEqual(finding["still_present_on"], [])
        [item] = finding["introduced"]
        self.assertEqual((item["commit"], item["refs"]), (bad, ["main"]))
        self.assertEqual([end["commit"] for end in item["removed_by"]], [fix])
        self.assertEqual((item["date"], item["exposed_until"], item["exposed_for"]),
                         ("2026-03-31T01:05:00Z", "2026-03-31T09:40:00Z", "8:35:00"))

    def test_clean_history_is_exit_0(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.assertIn("NOT FOUND", self.run_tool(SPEC, "-C", repo, code=0).stdout)

    def test_bad_version_in_the_very_first_commit(self):
        repo = self.repo()
        self.git(repo, "config", "log.showRoot", "false")
        first = self.commit(repo, "Start", {"package-lock.json": npm_lock(BAD)})
        self.assertEqual(self.only_finding(repo)["introduced"][0]["commit"], first)

    def test_same_version_of_another_package_is_not_a_hit(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(BAD, "axios-retry")})
        self.run_tool(SPEC, "-C", repo, code=0)

    def test_unmerged_branch_only(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.git(repo, "checkout", "-q", "-b", "renovate/axios")
        self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, DURING)
        self.git(repo, "checkout", "-q", "main")
        finding = self.only_finding(repo)
        self.assertEqual(finding["still_present_on"], ["renovate/axios"])
        self.assertEqual(finding["introduced"][0]["exposed_until"], "now")

    def test_side_branch_reverted_then_merged_and_deleted(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.git(repo, "checkout", "-q", "-b", "side")
        bad = self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, DURING)
        fix = self.commit(repo, "Undo", {"package-lock.json": npm_lock(GOOD)}, LATER)
        self.git(repo, "checkout", "-q", "main")
        self.commit(repo, "Other work", {"notes.txt": "x\n"})
        self.git(repo, "merge", "-q", "--no-ff", "-m", "Merge side", "side", date=LATER)
        self.git(repo, "branch", "-q", "-D", "side")
        [item] = self.only_finding(repo)["introduced"]
        self.assertEqual((item["commit"], item["removed_by"][0]["commit"]), (bad, fix))

    def test_merge_resolution_introduces(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.git(repo, "checkout", "-q", "-b", "side")
        self.commit(repo, "Side work", {"side.txt": "x\n"})
        self.git(repo, "checkout", "-q", "main")
        self.commit(repo, "Main work", {"main.txt": "x\n"})
        self.git(repo, "merge", "-q", "--no-ff", "--no-commit", "side")
        merge = self.commit(repo, "Merge side", {"package-lock.json": npm_lock(BAD)}, DURING)
        [item] = self.only_finding(repo)["introduced"]
        self.assertEqual(item["commit"], merge)

    def test_merge_of_a_bad_branch_is_not_a_second_introduction(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.git(repo, "checkout", "-q", "-b", "side")
        bad = self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, DURING)
        self.git(repo, "checkout", "-q", "main")
        self.commit(repo, "Main work", {"main.txt": "x\n"})
        self.git(repo, "merge", "-q", "--no-ff", "-m", "Merge side", "side", date=LATER)
        [item] = self.only_finding(repo)["introduced"]
        self.assertEqual((item["commit"], item["still_on"]), (bad, ["main", "side"]))

    def test_older_stash(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        for version in (BAD, "1.13.0"):
            self.write(repo, "package-lock.json", npm_lock(version))
            self.git(repo, "stash", date=DURING)
        self.assertEqual(self.only_finding(repo)["still_present_on"], ["stash@{1}"])

    def test_deleted_lockfile(self):
        repo = self.repo()
        self.commit(repo, "Start", {"web/package-lock.json": npm_lock(BAD)}, DURING)
        self.git(repo, "rm", "-q", "web/package-lock.json")
        gone = self.commit(repo, "Drop web", date=LATER)
        finding = self.only_finding(repo)
        self.assertEqual(finding["path"], "web/package-lock.json")
        self.assertEqual(finding["introduced"][0]["removed_by"][0]["commit"], gone)

    def test_uncommitted_lockfile(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.write(repo, "package-lock.json", npm_lock(BAD))
        finding = self.only_finding(repo)
        self.assertEqual((finding["introduced"], finding["still_present_on"]), ([], ["working tree"]))

    def test_dropped_commit_needs_reflog(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(GOOD)})
        self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, DURING)
        self.git(repo, "reset", "-q", "--hard", "HEAD~1")
        self.run_tool(SPEC, "-C", repo, code=0)
        self.assertIsNone(self.only_finding(repo, "--reflog")["introduced"][0]["exposed_until"])

    def test_window_labels(self):
        for date, label in ((EARLIER, "before-window"), (DURING, "during-publish-window"),
                            (LATER, "after-window")):
            repo = self.repo(label)
            self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)}, date)
            self.assertEqual(self.only_finding(repo, "--window", WINDOW)["label"], label)
        out = self.run_tool(SPEC, "-C", self.root, "--window", WINDOW, code=1).stdout
        self.assertLess(out.index("label: during"), out.index("label: before"))
        self.assertLess(out.index("label: before"), out.index("label: after"))


class Coverage(Base):
    def test_sweep_includes_bare_clones_and_json_totals(self):
        for name, version in (("team/shop", BAD), ("team/site", GOOD)):
            self.commit(self.repo(name), "Start", {"package-lock.json": npm_lock(version)})
        self.git(self.root, "clone", "-q", "--mirror", "team/shop", "mirror.git")
        report = self.report(SPEC, "-C", self.root)
        statuses = {os.path.basename(repo["path"]): repo["status"] for repo in report["repos"]}
        self.assertEqual(statuses, {"shop": "FOUND", "site": "NOT FOUND", "mirror.git": "FOUND"})
        self.assertEqual((report["totals"]["repos"], report["exit_code"]), (3, 1))

    def test_shallow_clone_is_incomplete(self):
        repo = self.repo()
        self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)})
        self.commit(repo, "Pin", {"package-lock.json": npm_lock(GOOD)})
        self.git(self.root, "clone", "-q", "--depth", "1", "file://" + repo, "short")
        self.assertIn("git fetch --unshallow", self.problems(os.path.join(self.root, "short")))

    def test_partial_clone_is_incomplete_and_fetches_nothing(self):
        repo = self.repo()
        self.commit(repo, "Bump", {"package-lock.json": npm_lock(BAD)})
        self.git(repo, "config", "uploadpack.allowFilter", "true")
        self.git(self.root, "clone", "-q", "--bare", "--filter=blob:none", "file://" + repo, "thin.git")
        self.assertIn("missing from this clone", self.problems(os.path.join(self.root, "thin.git")))

    def test_unreadable_lockfiles_are_incomplete(self):
        conflict = "<<<<<<< ours\n# yarn lockfile v1\n=======\n>>>>>>> theirs\n"
        cases = {"package-lock.json": ("{broken", "cannot be parsed"), "yarn.lock": (conflict, "conflict"),
                 "pnpm-lock.yaml": ("hello: 1\n", "unknown pnpm"), "bun.lock": ("{}", "not read"),
                 "npm-shrinkwrap.json": ("[" * 200000, "cannot be parsed"),
                 "package.json": ("{}", "no npm lockfile"), "notes.txt": ("x", "no lockfile found")}
        for number, (name, (content, message)) in enumerate(cases.items()):
            with self.subTest(name):
                repo = self.repo(f"r{number}")
                self.commit(repo, "Start", {name: content})
                self.assertIn(message, self.problems(repo))

    def test_unpinned_and_included_requirements(self):
        repo = self.repo()
        self.commit(repo, "Start", {
            "requirements.txt": "litellm>=1.0\n-r other.txt\n-r requirements-a.txt\n",
            "requirements-a.txt": "b==2.0\n", "other.txt": "c==3.0\n"})
        problems = self.problems(repo, "pypi:litellm==1.82.8")
        self.assertIn("lists pypi:litellm without an exact version", problems)
        self.assertIn("refers to other.txt", problems)
        self.assertNotIn("requirements-a.txt", problems)

    def test_included_requirements_must_exist_in_the_repository(self):
        spec = "pypi:litellm==1.82.8"
        self.write(self.root, "shared/requirements.txt", "litellm==1.82.8\n")
        outside = os.path.join(self.root, "shared", "requirements.txt")
        for number, target in enumerate(("requirements-base.txt", "../shared/requirements.txt", outside)):
            with self.subTest(target):
                repo = self.repo(f"r{number}")
                self.commit(repo, "Start", {"requirements.txt": f"-r {target}\n"})
                self.assertIn(f"refers to {target}", self.problems(repo, spec))

        repo = self.repo("complete")
        self.commit(repo, "Start", {"requirements/ci.txt": "-r ../requirements.txt\n",
                                    "requirements.txt": "b==2.0\n"})
        self.run_tool(spec, "-C", repo, code=0)
        os.remove(os.path.join(repo, "requirements.txt"))  # still in the commit, not in the working tree
        self.assertIn("refers to ../requirements.txt", self.problems(repo, spec))

    def test_included_requirements_are_checked_in_the_matching_commit(self):
        repo = self.repo()
        self.commit(repo, "Start", {"requirements.txt": "-r requirements-base.txt\n"})
        self.commit(repo, "Add the missing file", {"requirements-base.txt": "b==2.0\n"})
        self.assertIn("refers to requirements-base.txt", self.problems(repo, "pypi:litellm==1.82.8"))

    def test_found_wins_over_incomplete(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(BAD), "yarn.lock": "what is this\n"})
        self.assertIn("unknown yarn.lock layout", self.problems(repo, code=1))

    def test_no_repository(self):
        os.makedirs(os.path.join(self.root, "empty"))
        self.assertIn("no git repository", self.problems(os.path.join(self.root, "empty")))
        self.assertIn("cannot read this folder", self.problems(os.path.join(self.root, "absent")))

    def test_oversized_blob_is_skipped_and_the_next_one_is_read(self):
        repo = self.repo()
        self.commit(repo, "Start", {"a.txt": "x" * 5000, "b.txt": "small"})
        ids = [self.git(repo, "rev-parse", "HEAD:" + name) for name in ("a.txt", "b.txt")]
        limit, everlocked.MAX_BLOB = everlocked.MAX_BLOB, 1000
        try:
            blobs = list(everlocked.read_blobs(repo, [ids[0], "0" * 40, ids[1]]))
        finally:
            everlocked.MAX_BLOB = limit
        self.assertIn("larger than", blobs[0][2])
        self.assertEqual([data for _, data, _ in blobs], [None, None, b"small"])


class Safety(Base):
    def test_control_characters_never_reach_the_terminal(self):
        repo = self.repo()
        self.commit(repo, "\x1b[31mred\u202e title", {"a\x1b]0;b/package-lock.json": npm_lock(BAD)})
        done = self.run_tool(SPEC, "-C", repo, code=1)
        for char in ("\x1b", "\u202e", "\x07"):
            self.assertNotIn(char, done.stdout + done.stderr)
        self.assertIn("?[31mred? title", done.stdout)

    def test_symlinked_lockfile_is_not_followed(self):
        repo = self.repo()
        self.write(self.root, "outside.json", npm_lock(BAD))
        os.symlink(os.path.join(self.root, "outside.json"), os.path.join(repo, "package-lock.json"))
        self.commit(repo, "Link")
        self.assertIn("symbolic link", self.problems(repo))

    def test_repository_is_left_unchanged(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(BAD)})

        def snapshot():
            return {os.path.join(folder, name): os.stat(os.path.join(folder, name)).st_mtime_ns
                    for folder, _, names in os.walk(repo) for name in names}
        before = snapshot()
        self.run_tool(SPEC, "-C", repo, "--reflog", code=1)
        self.assertEqual(snapshot(), before)


class Input(Base):
    def test_spec_forms(self):
        npm = {("npm", "axios", "1.14.1"), ("npm", "axios", "0.30.4")}
        for text in ("npm:axios@1.14.1,0.30.4", "axios@1.14.1 || 0.30.4", "`axios@v1.14.1, 0.30.4`"):
            self.assertEqual(everlocked.parse_entry(text), npm, text)
        self.assertEqual(everlocked.parse_entry("npm:@scope/pkg@1.0.0"), {("npm", "@scope/pkg", "1.0.0")})
        self.assertEqual(everlocked.parse_entry("Lite_LLM[proxy]==v1.82.8"), {("pypi", "lite-llm", "1.82.8")})

    def test_pasted_list(self):
        text = ("# advisory\n\n- axios@1.14.1  # latest\n* pypi:litellm==1.82.8\n2. @s/p@1.0.0\n"
                "package,version\naxios,0.30.4\n\"left\"\t\"2.0.0\"\n")
        self.assertEqual(everlocked.parse_list(text, "npm"), {
            ("npm", "axios", "1.14.1"), ("npm", "axios", "0.30.4"), ("npm", "@s/p", "1.0.0"),
            ("npm", "left", "2.0.0"), ("pypi", "litellm", "1.82.8")})

    def test_ecosystem_option_applies_only_to_package_version_lines(self):
        text = "left,2.0.0\nlitellm==1.82.8\naxios@1.14.1\n"
        for eco in ("npm", "pypi"):
            self.assertEqual(everlocked.parse_list(text, eco), {
                (eco, "left", "2.0.0"), ("pypi", "litellm", "1.82.8"), ("npm", "axios", "1.14.1")})
        self.assertEqual(everlocked.parse_entry("npm:left,2.0.0", "pypi"), {("npm", "left", "2.0.0")})
        repo = self.repo()
        self.commit(repo, "Start", {
            "package-lock.json": npm_lock(GOOD),
            "poetry.lock": '[[package]]\nname = "litellm"\nversion = "1.82.8"\n'})
        done = self.run_tool("-f", "-", "--ecosystem", "npm", "-C", repo, code=1,
                             stdin="left,2.0.0\nlitellm==1.82.8\n")
        self.assertIn("pypi:litellm==1.82.8 in ", done.stdout)

    def test_list_from_stdin(self):
        repo = self.repo()
        self.commit(repo, "Start", {"package-lock.json": npm_lock(BAD)})
        done = self.run_tool("-f", "-", "-C", repo, code=1, stdin="- axios@1.14.1\n- axios@0.30.4\n")
        self.assertIn("Loaded 2 versions of 1 package (npm 2, pypi 0)", done.stdout)

    def test_bad_input_is_named_and_exits_2(self):
        done = self.run_tool("-f", "-", code=2, stdin="axios@1.14.1\nall of \x1b[2J them\n")
        self.assertIn("line 2", done.stderr)
        self.assertIn("all of ?[2J them", done.stderr)
        self.assertEqual(done.stdout, "")
        for args in (["axios@^1.14.0"], ["axios@1.x"], ["litellm==1.82.*"], ["axios"], [], ["a b@1.0.0"],
                     [SPEC, "--window", "yesterday"], [SPEC, "--window", "2026-04-02..2026-04-01"],
                     ["-f", "absent.txt"]):
            with self.subTest(args):
                self.assertIn("everlocked: error:", self.run_tool(*args, code=2).stderr)


class Parsers(unittest.TestCase):
    def check(self, parser, text, expected, eco="npm"):
        found, warnings = everlocked.parse(parser, text if isinstance(text, bytes) else text.encode())
        self.assertEqual(warnings, [])
        self.assertEqual(found, {(eco, name, version) for name, version in expected})

    def test_npm(self):
        v1 = {"lockfileVersion": 1, "dependencies": {
            "a": {"version": "1.0.0", "dependencies": {"@s/b": {"version": "2.0.0"}}},
            "nick": {"version": "npm:axios@1.14.1"}, "g": {"version": "git+ssh://example.com/g"}}}
        self.check(everlocked.parse_npm, json.dumps(v1),
                   {("a", "1.0.0"), ("@s/b", "2.0.0"), ("axios", "1.14.1"), ("g", None)})
        v3 = {"lockfileVersion": 3, "packages": {
            "": {"version": "9.9.9"}, "node_modules/a/node_modules/@s/b": {"version": "2.0.0"},
            "node_modules/nick": {"name": "axios", "version": "1.14.1"},
            "node_modules/w": {"link": True, "resolved": "w"}, "w": {"version": "1.0.0"}}}
        self.check(everlocked.parse_npm, json.dumps(v3), {("@s/b", "2.0.0"), ("axios", "1.14.1")})

    def test_yarn(self):
        v1 = ('# yarn lockfile v1\n\n\n"@s/b@^1.0.0", "@s/b@^1.1.0":\n  version "1.1.0"\n  dependencies:\n'
              '    version "^3.0.0"\n\naxios@^1.0.0:\n  version "1.14.1"\n\n'
              '"nick@npm:left@^2.0.0":\n  version "2.0.0"\n')
        self.check(everlocked.parse_yarn, v1.replace("\n", "\r\n"),
                   {("@s/b", "1.1.0"), ("axios", "1.14.1"), ("left", "2.0.0")})
        berry = ('__metadata:\n  version: 8\n\n"axios@npm:^1.0.0, axios@npm:^1.1.0":\n  version: 1.14.1\n'
                 '  resolution: "axios@npm:1.14.1"\n\n"nick@npm:@s/b@^2.0.0":\n  version: 2.0.0\n\n'
                 '? "long@npm:^1.0.0"\n:\n  version: 1.0.0\n')
        self.check(everlocked.parse_yarn, berry, {("axios", "1.14.1"), ("@s/b", "2.0.0"), ("long", "1.0.0")})

    def test_pnpm(self):
        text = ("lockfileVersion: '9.0'\nimporters:\n  .:\n    dependencies: {}\npackages:\n\n"
                "  /a/1.0.0:\n    dev: true\n  /@s/b/2.0.0_react@18.0.0:\n    dev: true\n"
                "  /c@3.0.0(react@18.0.0):\n    dev: true\n  '@s/d@4.0.0':\n    dev: true\n"
                "snapshots:\n  axios@1.14.1(debug@4.0.0(x@1.0.0)): {}\n  lodash.merge@4.6.2: {}\n")
        self.check(everlocked.parse_pnpm, text, {
            ("a", "1.0.0"), ("@s/b", "2.0.0"), ("c", "3.0.0"), ("@s/d", "4.0.0"), ("axios", "1.14.1"),
            ("lodash.merge", "4.6.2")})

    def test_requirements(self):
        text = ("--index-url https://example.com/simple\nLite_LLM[proxy]==1.82.8 ; python_version > '3' \\\n"
                "    --hash=sha256:00\n    # via x\nb === 2.0\nc>=1,<2\nd==1.*\ne @ https://example.com/e.whl\n")
        expected = {("lite-llm", "1.82.8"), ("b", "2.0"), ("c", None), ("d", None), ("e", None)}
        self.check(everlocked.parse_requirements, text, expected, "pypi")
        self.check(everlocked.parse_requirements, text.encode("utf-16"), expected, "pypi")

    def test_poetry_and_uv(self):
        poetry = ('[[package]]\nname = "LiteLLM"\nversion = "1.82.8"\n\n[package.dependencies]\n'
                  'name = "9.9"\n\n[[package]]\nname = "b"\nversion = "2.0"\n\n[metadata]\nlock-version = "2.0"\n')
        self.check(everlocked.parse_toml_lock, poetry, {("litellm", "1.82.8"), ("b", "2.0")}, "pypi")
        uv = ('version = 1\n\n[[package]]\nname = "b"\nversion = "2.0"\nsource = { registry = "x" }\n'
              'dependencies = [\n    { name = "c", version = "7.0" },\n]\n')
        self.check(everlocked.parse_toml_lock, uv, {("b", "2.0")}, "pypi")

    def test_paths(self):
        self.assertEqual(everlocked.classify("a/node_modules/b/package-lock.json"), (None, None))
        for path in ("requirements.txt", "x/requirements-dev.lock", "requirements/ci.txt"):
            self.assertEqual(everlocked.classify(path), ("pypi", everlocked.parse_requirements))


class Readme(Base):
    def test_example_is_the_real_output(self):
        for name in ("api", "shop", "site"):
            self.repo("clones/" + name)
        clones = os.path.join(self.root, "clones")
        self.commit(clones + "/api", "Start", {"package.json": "{}\n"})
        self.commit(clones + "/site", "Start", {"yarn.lock": "# yarn lockfile v1\n"})
        for message, version, date in (("Start", GOOD, EARLIER), ("Bump axios to 1.14.1", BAD, DURING),
                                       ("Pin axios to 1.14.0", GOOD, LATER)):
            self.commit(clones + "/shop", message, {"package-lock.json": npm_lock(version)}, date)
        done = self.run_tool("npm:axios@1.14.1,0.30.4", "-C", clones, "--window", WINDOW, code=1)
        output = re.sub(r"\b[0-9a-f]{12}\b", "x" * 12, done.stdout.replace(clones, "/home/user/clones"))
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as handle:
            self.assertIn(output, handle.read())


if __name__ == "__main__":
    unittest.main()
