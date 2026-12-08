"""A provider is one connection (GitHub, Microsoft 365, Jira, Telegram, …): how to collect, check and
configure it, and which kinds of events (of which classes) it emits.

Everything product-specific lives in the provider; the core iterates over providers and kinds.
A new source = one module with a collector and a `PROVIDER`, registered in sources/__init__.py.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable


if TYPE_CHECKING:
    from ..models import Event
    from ..timeutil import Day

CollectFn = Callable[["Day", dict[str, Any], dict[str, Any]], Any]

# personal.yaml keys of a service reached over REST or MCP (see default_config.toml)
SERVICE_KEYS = ("url", "access", "auth", "flavor", "vpn", "mcp_url", "mcp_server")


@dataclass
class CheckCtx:
    """What a provider's doctor check may use."""
    day: "Day"
    cfg: dict[str, Any]
    mcp: dict[str, str]  # `claude mcp list` statuses (only when some source uses MCP through Claude)


@dataclass(frozen=True)
class EntityType:
    """An entity of the history graph that belongs to a provider (gh:acme/widgets#42, jira:ABC-12, tg:123)."""
    prefix: str   # key prefix before ':'
    role: str     # pr | issue | ticket (has a workflow status in meta.status) | chat
    label: str = ""  # in the period report: filter option ("GitHub PR")
    short: str = ""  # … and the short tag next to a key ("PR")


@dataclass
class Provider:
    name: str
    label: str
    collect: CollectFn
    kinds: list[str] = field(default_factory=list)  # kinds it emits (classes.KINDS); its classes follow from them
    default_kind: str | None = None  # meaning of its events whose kind is unknown (user-configured kinds)
    agent_kinds: set[str] = field(default_factory=set)  # kinds an AI agent session may have posted (linking.py)
    phase: int = 1  # 2: needs the first phase's events (cfg["_context_events"]) for discovery
    order: int = 1000  # display order in the report and the summary input

    # ---- configuration ----
    defaults: dict[str, Any] = field(default_factory=dict)  # [sources.<name>] defaults (under default_config.toml)
    personal_keys: dict[str, tuple[str, ...]] = field(default_factory=dict)  # personal.yaml key -> config path
    service: bool = False       # reached over REST (access: api) or an MCP server (access: mcp): SERVICE_KEYS
    service_example: str = ""   # example address for `mwd init`
    configure: Callable[[dict[str, Any], dict[str, Any]], None] | None = None  # (src, cfg) after config load
    configure_personal: Callable[[dict[str, Any]], None] | None = None          # (cfg) after personal.yaml
    browser_rules: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None  # service pages in history

    # ---- doctor ----
    check: Callable[[str, dict[str, Any], CheckCtx], Any] | None = None  # None: generic REST/MCP service check
    check_when_off: bool = False   # its check explains how to turn it on
    off_fix: str | None = None
    requires_bin: tuple[str, str] | None = None  # (binary, how to install)
    claude_ai_connector: str | None = None  # a claude.ai connector (name): Claude Code must use a claude.ai account
    api_base: Callable[[dict[str, Any]], str] | None = None  # REST base, when it differs from url
    api_client: Callable[[dict[str, Any], dict[str, Any] | None], Any] | None = None  # access: api (rest_api.py)

    # ---- entities (history graph) ----
    issue_keys: bool = False  # issue ids look like ABC-123: tags of its events name its projects
    projects: Callable[[dict[str, Any]], list[str]] | None = None  # configured project keys (issue_keys only)
    entity_types: dict[str, EntityType] = field(default_factory=dict)
    subject: Callable[["Event", Any], None] | None = None                # (event, acc): what its events are about
    view_subject: Callable[["Event", str, Any], None] | None = None      # (browser event, page id, acc)
    mentions: Callable[[str, "Event", Any, Any], None] | None = None     # (text, event, acc, ctx)
    agent_write_subject: Callable[[str, Any], None] | None = None        # (command, acc): what an agent wrote to
    agent_match: Callable[[str, "Event"], bool] | None = None            # can this command have made the event?
    # How AI-session logs show a write to this provider (sessions_common.py):
    agent_commands: Callable[[str], list[str]] | None = None  # shell command -> write fragments (gh pr comment …)
    agent_mcp: str | None = None         # regex on the full MCP tool name: the write goes to this provider
    agent_mcp_writes: str | None = None  # regex on the tool's own name: which of its MCP tools write

    # ---- CLI and setup ----
    commands: Callable[[Any], None] | None = None  # add subcommands to argparse subparsers
    init_question: str | None = None               # `mwd init`: "turn it on?" (None: not asked)
    init_default: Callable[[dict[str, Any]], bool] | bool = False
    init_details: Callable[..., tuple[dict[str, Any], list[str]]] | None = None  # (ask, yes) -> (yaml section, env vars)
    init_sections: dict[str, dict[str, Any]] = field(default_factory=dict)  # personal.yaml sections `mwd init` writes
    init_hint: str | None = None  # printed after saving when it is on ({env} = path of the .env file)
