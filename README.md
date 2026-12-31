# everlocked

Paste the bad npm or PyPI versions from an advisory and learn whether any of your git repositories ever locked them, on any branch, in any past commit.

On 31 March 2026, axios 1.14.1 and 0.30.4 were published to npm with malicious code and removed a few hours later. A lockfile that is clean today says nothing about that morning. everlocked reads the history of every clone in a folder and answers for each one: `FOUND`, `NOT FOUND`, or `INCOMPLETE` when something could not be read.

## Example

Three clones: `shop` took the bad version and later pinned back, `site` never had it, `api` has a `package.json` but no lockfile.

```
$ everlocked npm:axios@1.14.1,0.30.4 -C /home/user/clones --window 2026-03-31T00:21Z..2026-03-31T03:15Z
Loaded 2 versions of 1 package (npm 2, pypi 0)

INCOMPLETE  /home/user/clones/api  (1 coverage problem)
FOUND       /home/user/clones/shop  (1 finding)
NOT FOUND   /home/user/clones/site

1. npm:axios@1.14.1 in /home/user/clones/shop
   file: package-lock.json
   first locked: 2026-03-31T01:05:00Z  xxxxxxxxxxxx  Ana Example  Bump axios to 1.14.1
     label: during-publish-window
     branches and tags: main
     removed: 2026-03-31T09:40:00Z  xxxxxxxxxxxx  Ana Example  Pin axios to 1.14.0
     exposure: 2026-03-31T01:05:00Z to 2026-03-31T09:40:00Z (8:35:00)
   still present on: nothing
   next step: search CI logs and developer machines for installs in the exposure period;
              rotate every secret reachable from a machine that installed it

Coverage
  read: 3 repos, 3 refs, 5 commits touching dependency files, 3 lockfile versions, 2 working tree files
  problems: 1
    /home/user/clones/api: npm project files but no npm lockfile, now or in history
      fix: check CI logs and registry proxy logs; git holds no record of versions
  limits: Locked is not proof of installed, and not found is not proof of safety. Git cannot show npx or pipx runs, installs that never reached a commit, or branches that were not fetched.
```

The test suite builds these three repositories and compares this block with the output. Only the folder and the commit ids (`xxxxxxxxxxxx`) are replaced.

## Install

It needs Python 3.9 or later and `git`. There is nothing else to install. From a copy of this folder:

```
install -m 755 everlocked.py ~/.local/bin/everlocked
```

You can also run `python3 everlocked.py` directly. Tested on Debian 13, Python 3.13.

## Usage

```
everlocked [SPEC ...] [-f LIST] [--ecosystem npm|pypi] [-C PATH ...]
           [--window START..END] [--reflog] [--json]
```

- `SPEC`: `npm:axios@1.14.1`, `npm:@scope/pkg@1.0.0`, `pypi:litellm==1.82.8`. Without a prefix, `==` means PyPI and `@` means npm. `name@1.0.0,1.0.1` and `name@1.0.0 || 1.0.1` list several versions. Ranges are refused.
- `-f LIST`: a pasted list, one entry per line; `-` reads stdin. Bullets, blank lines and `#` comments are ignored. `package,version` lines (comma or tab) need `--ecosystem`, which does not change the meaning of `==`, `@` or a prefix on other lines. Any other line stops the run and is named.
- `-C PATH`: a repository, or a folder searched 3 levels deep for repositories, bare and mirror clones included. Repeatable. Symbolic links are not followed.
- `--window`: when the bad version was available. Findings are labelled `during-publish-window`, `after-window` or `before-window`, and sorted by urgency. None is hidden.
- `--reflog`: also read local commits dropped by a reset or rebase.
- `--json`: the same data for scripts.

Run `git fetch --all` in each clone first: everlocked never uses the network.

| Exit code | Meaning |
| --- | --- |
| 0 | not found, everything was read |
| 1 | found, even if something else could not be read |
| 2 | incomplete, or an error |

These make a repository `INCOMPLETE`, each with a suggested fix: shallow clone, missing or oversized (over 50 MB) file content, a lockfile that cannot be parsed or has conflict markers, a wanted package listed without an exact version, a requirements file that refers to a URL, or to a file that is not read, is outside the repository or is absent from the same commit, a lockfile format that is not supported, no lockfile.

## How it works

1. `git log --all --full-history -m` lists every commit that touched a lockfile, including side branches that were reverted, merged and deleted. Stashes are read too.
2. Each distinct lockfile version is parsed once, so a version string that belongs to another package does not match.
3. Each version is compared with its parents. A merge introduces a package version only if no parent had it.
4. From each introducing commit, everlocked follows the descendants to the first removal on each line, or to a branch, tag or stash that still has the version. It also reads lockfiles in the working tree.

Files read: `package-lock.json`, `npm-shrinkwrap.json`, `yarn.lock` (v1 and Berry), `pnpm-lock.yaml`, `poetry.lock`, `uv.lock`, `*requirements*.txt`, `*requirements*.lock`, `*constraints*.txt` and `requirements/*.txt`. Anything under `node_modules/` is ignored.

It writes nothing into the repositories, checks out nothing and runs no code from them. Control characters in names, subjects and paths are printed as `?`.

## What it does not do

- "Locked" is not proof of "installed", and "not found" is not proof of safety. Git does not record `npx` or `pipx` runs, or installs that never reached a commit.
- It has no malware database. It looks only for the versions you give it.
- It does not read `bun.lock`, `bun.lockb`, `Pipfile.lock` or `pdm.lock`. It reports them as `INCOMPLETE`.
- A `requirements.txt` often lists only direct dependencies. Packages it does not name cannot be found.
- Versions are compared as text: PyPI `1.0` and `1.0.0` are different.
- Submodules are separate repositories. Scan their own clones.
- Dates come from commits, and their authors can set them to anything.
- A renamed lockfile is reported as removed at the old path and introduced at the new one.

## Similar tools

- [pastlock](https://github.com/naimatullah32/pastlock) checks git history against known malware reports, and reads more lockfile formats. Prefer it to audit a project against all known malware. everlocked suits an incident in progress: versions pasted by hand, many clones in one run, `INCOMPLETE` instead of a silent pass.
- [hemlock](https://github.com/xzycd/hemlock) has a `history` command that follows one package along the main line. Prefer it if that is all you need.
- [git-pkgs](https://github.com/git-pkgs/git-pkgs) indexes the dependency history of a repository. Prefer it for general questions about dependencies over time.

## Tests

```
python3 -m unittest discover -s tests -v
```

Built with Claude Code.

## License

MIT, see [LICENSE](LICENSE).
