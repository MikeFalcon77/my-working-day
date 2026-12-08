"""My commits from local git repositories — the reliable source for "commits I wrote that day".

- `--all --reflog` also sees branches already deleted after merge (worktree cleanup);
- `--no-merges` drops GitHub UI merge commits where I'm only the one who clicked Merge;
- the day is decided by the AUTHOR date (when the change was written); a rebase keeps it,
  so rebased copies are de-duplicated by (author date, subject); re-pushes of older commits
  fall outside the day.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from ..models import Event, SourceResult, clip, stable_id
from ..timeutil import Day, parse_ts, to_local_iso

SEP = "\x1f"


def find_repos(roots: list[str], depth: int) -> list[Path]:
    out: list[Path] = []

    def walk(d: Path, level: int) -> None:
        if (d / ".git").is_dir():  # a .git *file* is a worktree: its commits live in the main repo
            out.append(d)
            return
        if level >= depth:
            return
        try:
            subdirs = [x for x in d.iterdir() if x.is_dir() and not x.name.startswith(".")]
        except OSError:
            return
        for x in sorted(subdirs):
            walk(x, level + 1)

    for r in roots:
        root = Path(r).expanduser()
        if root.is_dir():
            walk(root, 0)
    return out


def repo_commits(repo: Path, day: Day, author_re: str) -> list[dict[str, str]]:
    fmt = SEP.join(["%H", "%aI", "%an", "%ae", "%s", "%D"])
    cmd = ["git", "-C", str(repo), "log", "--all", "--reflog", "--no-merges", "-i", "--extended-regexp",
           f"--author={author_re}", f"--since={day.start.isoformat()}", f"--format={fmt}"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[:200])
    rows = []
    for line in proc.stdout.splitlines():
        parts = line.split(SEP)
        if len(parts) == 6:
            rows.append(dict(zip(("sha", "adate", "name", "email", "subject", "refs"), parts)))
    return rows


def collect(day: Day, src: dict[str, Any], cfg: dict[str, Any]) -> SourceResult:
    res = SourceResult("git", raw={"repos_scanned": 0, "repos_with_commits": []})
    repos = find_repos(src.get("roots", []), int(src.get("max_depth", 2)))
    res.raw["repos_scanned"] = len(repos)
    author_re = src.get("author_pattern") or ""
    if not author_re:
        raise RuntimeError("me.git_author_pattern is empty in personal.yaml")
    seen_sha: set[str] = set()
    seen_change: set[tuple[str, str]] = set()
    for repo in repos:
        try:
            rows = repo_commits(repo, day, author_re)
        except (RuntimeError, subprocess.TimeoutExpired, OSError) as e:
            res.warnings.append(f"{repo.name}: {e}")
            continue
        n = 0
        for r in rows:
            adate = parse_ts(r["adate"])
            if not day.contains(adate) or r["sha"] in seen_sha:
                continue
            key = (r["adate"], r["subject"])
            seen_sha.add(r["sha"])
            if key in seen_change:  # same change rebased/cherry-picked
                continue
            seen_change.add(key)
            n += 1
            branch = next((x.strip().removeprefix("HEAD -> ") for x in r["refs"].split(",")
                           if x.strip() and not x.strip().startswith("tag:")), "")
            res.events.append(Event(
                id=stable_id("git", r["sha"]), source="git", kind="commit", ts=to_local_iso(adate),
                title=f"commit {repo.name}: {clip(r['subject'], 120)}", actor=r["name"],
                tags=[repo.name], meta={"repo": repo.name, "sha": r["sha"][:12], "branch": branch or None},
            ))
        if n:
            res.raw["repos_with_commits"].append(repo.name)
    return res


# ------------------------------------------------------------------ provider
from ..sources.provider import Provider  # noqa: E402


def _check(name: str, src: dict[str, Any], ctx: Any) -> Any:
    from ..checks import FAIL, OK, Check

    repos = find_repos(src.get("roots", []), int(src.get("max_depth", 2)))
    return Check(name, "Git (local)", OK if repos else FAIL, f"{len(repos)} repo(s) in {', '.join(src.get('roots', []))}",
                 None if repos else "set git.roots in personal.yaml")


PROVIDER = Provider(
    name="git", label="Git (local)", collect=collect, order=40,
    kinds=["commit"],
    personal_keys={"me.git_author_pattern": ("sources", "git", "author_pattern"),
                   "git.roots": ("sources", "git", "roots")},
    check=_check, requires_bin=("git", "xcode-select --install"),
    init_question="Local git commits", init_default=lambda d: bool(d.get("roots")),
)
