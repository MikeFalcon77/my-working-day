"""People of a code project (GitHub accounts + commit authors) and deterministic name matching.

Used to keep only Telegram chats with project people. Matching rules, in order:
  1. Telegram username == GitHub login (case-insensitive).
  2. Two-part names: surnames similar (>= SURNAME_SIM after Cyrillic->Latin transliteration,
     so Kovalenko ~ Kowalenko) AND first names start with the same letter.
  3. One-part Telegram name like "IPetrov": equals initial+surname of a project person.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

CACHE_DIR = Path("~/.cache/mwd").expanduser()
CACHE_TTL_S = 24 * 3600
SURNAME_SIM = 0.85

# Russian alphabet -> Latin, to match Cyrillic names with Latin logins. Real data, keep as is.
TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t",
     "u", "f", "kh", "ts", "ch", "sh", "shch", "", "y", "", "e", "yu", "ya"],
))
BOT_RE = re.compile(r"\[bot\]$|^(dependabot|github-actions|renovate|claude|copilot)", re.I)


def translit(s: str) -> str:
    return "".join(TRANSLIT.get(ch, ch) for ch in s.lower())


def tokens(name: str | None) -> list[str]:
    if not name:
        return []
    name = re.sub(r"([a-z])([A-Z])", r"\1 \2", name)  # camelCase -> camel Case
    return [t for t in re.split(r"[^a-z0-9]+", translit(name)) if t]


def sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


@dataclass(frozen=True)
class Person:
    login: str | None
    name: str | None

    @property
    def label(self) -> str:
        return " / ".join(x for x in (self.name, f"@{self.login}" if self.login else None) if x)


def _cached(key: str, loader) -> Any:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = CACHE_DIR / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', key)}.json"
    if p.exists() and time.time() - p.stat().st_mtime < CACHE_TTL_S:
        return json.loads(p.read_text())
    data = loader()
    p.write_text(json.dumps(data, ensure_ascii=False))
    return data


def github_people(repo: str) -> list[dict[str, Any]]:
    owner, name = repo.split("/", 1)
    query = ("query($o:String!,$n:String!,$c:String){repository(owner:$o,name:$n){mentionableUsers(first:100,after:$c)"
             "{pageInfo{hasNextPage endCursor} nodes{login name}}}}")

    def load() -> list[dict[str, Any]]:
        out, cursor = [], None
        for _ in range(20):
            cmd = ["gh", "api", "graphql", "-f", f"query={query}", "-F", f"o={owner}", "-F", f"n={name}"]
            if cursor:
                cmd += ["-F", f"c={cursor}"]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            if proc.returncode:
                raise RuntimeError(f"gh graphql {repo}: {proc.stderr.strip()[:200]}")
            page = json.loads(proc.stdout)["data"]["repository"]["mentionableUsers"]
            out += page["nodes"]
            if not page["pageInfo"]["hasNextPage"]:
                break
            cursor = page["pageInfo"]["endCursor"]
        return out

    return _cached(f"github-people-{repo}", load)


def git_authors(path: str, since: str = "1.year") -> list[str]:
    repo = Path(path).expanduser()

    def load() -> list[str]:
        proc = subprocess.run(["git", "-C", str(repo), "log", f"--since={since}", "--format=%an"],
                              capture_output=True, text=True, timeout=60)
        return sorted(set(proc.stdout.splitlines())) if proc.returncode == 0 else []

    return _cached(f"git-authors-{repo}", load)


def project_people(repos: list[str], local_repos: list[str]) -> list[Person]:
    people: set[Person] = set()
    for r in repos:
        for u in github_people(r):
            if not BOT_RE.search(u.get("login") or ""):
                people.add(Person(u.get("login"), u.get("name")))
    for path in local_repos:
        for author in git_authors(path):
            if not BOT_RE.search(author):
                people.add(Person(None, author))
    return sorted(people, key=lambda p: (p.name or "", p.login or ""))


def match_person(first: str | None, last: str | None, username: str | None, display: str | None,
                 people: list[Person]) -> tuple[Person, str] | None:
    """Return (person, reason) for a Telegram user, or None. Deterministic; first rule that hits wins."""
    if username:
        for p in people:
            if p.login and p.login.lower() == username.lower():
                return p, f"username @{username} = GitHub @{p.login}"
    variants = [tokens(" ".join(x for x in (first, last) if x)), tokens(display)]
    for tg in (v for v in variants if v):
        for p in people:
            for src in (p.name, p.login):
                pt = tokens(src)
                if len(tg) >= 2 and len(pt) >= 2:
                    # any order: "Petrov Ivan" vs "Ivan Petrov"
                    for a_first, a_last in ((tg[0], tg[-1]), (tg[-1], tg[0])):
                        if len(a_last) >= 4 and sim(a_last, pt[-1]) >= SURNAME_SIM and a_first[0] == pt[0][0]:
                            return p, f"'{' '.join(tg)}' ≈ '{src}'"
                if len(tg) == 1 and len(pt) >= 2 and len(tg[0]) >= 5:
                    compact = pt[0][0] + pt[-1]
                    if sim(tg[0], compact) >= 0.9:
                        return p, f"'{tg[0]}' = initial+surname of '{src}'"
    return None
