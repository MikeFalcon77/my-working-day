from __future__ import annotations

from . import bitbucket, browser, claude_code, codex, discord, git, github, jira, telegram
from .base import CollectFn
from .mcp_source import make_collector

COLLECTORS: dict[str, CollectFn] = {
    "claude_code": claude_code.collect,
    "codex": codex.collect,
    "git": git.collect,
    "github": github.collect,
    "browser": browser.collect,
    "m365": make_collector("m365"),
    "jira": jira.collect,
    "confluence": make_collector("confluence"),
    "bitbucket": bitbucket.collect,
    "telegram": telegram.collect,
    "discord": discord.collect,
}

# Second-phase sources get the first phase's events (cfg["_context_events"]) for discovery.
PHASE2 = {"bitbucket", "jira"}  # jira: issue keys opened in the browser
