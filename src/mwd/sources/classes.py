"""Source classes: what kind of system a source is, independent of which product it is.

Messenger (Telegram, Teams chats, Zulip…), Mail, Calendar, Tracker (Jira, YouTrack, GitHub Issues…),
Code review (GitHub PRs, Bitbucket…), Wiki (Confluence, Notion…), VCS, AI sessions, Browser, Presence.

Event kinds belong to classes, not to products: a Telegram message and a Zulip message are both
`msg_sent`; the source says which system it came from. The core (stats, entities, the LLM prompt, the
reports) reads the meaning of an event from its `Kind` and never compares source names. A provider
(one connection: GitHub, Microsoft 365, …) lists the kinds it emits; see provider.py.
"""

from __future__ import annotations

from dataclasses import dataclass

MESSENGER = "messenger"
MAIL = "mail"
CALENDAR = "calendar"
TRACKER = "tracker"
CODE_REVIEW = "code_review"
WIKI = "wiki"
VCS = "vcs"
AI = "ai_sessions"
BROWSER = "browser"
PRESENCE = "presence"

CLASS_LABELS = {
    MESSENGER: "Messengers", MAIL: "Mail", CALENDAR: "Calendar", TRACKER: "Trackers", CODE_REVIEW: "Code review",
    WIKI: "Wiki / docs", VCS: "Version control", AI: "AI agent sessions", BROWSER: "Browser",
    PRESENCE: "Presence",
}


@dataclass(frozen=True)
class Kind:
    name: str
    cls: str
    role: str
    mine: bool = True              # my action (False: context — others did it, or it was sent to me)
    target_cls: str | None = None  # browser views: the class of the opened page (its provider: meta.site)
    prompt: str = ""               # what it means, for the LLM prompt

    @property
    def pr_action(self) -> bool:
        """Counted in pr_actions / prs: my own work on PRs."""
        return self.cls == CODE_REVIEW and self.mine


def _k(name: str, cls: str, mine: bool = True, target_cls: str | None = None, prompt: str = "") -> Kind:
    role = name.split("_", 1)[1] if "_" in name else name  # msg_sent -> sent, pr_review_comment -> review_comment
    return Kind(name, cls, role, mine, target_cls, prompt)


KINDS: dict[str, Kind] = {k.name: k for k in [
    # messenger
    _k("msg_sent", MESSENGER, prompt="my message in a chat"),
    _k("msg_received", MESSENGER, mine=False, prompt="a message to me / in a chat where I wrote"),
    _k("msg_broadcast", MESSENGER, mine=False, prompt="an announcement to everyone I did not reply to"),
    # mail
    _k("mail_sent", MAIL, prompt="an email I sent"),
    _k("mail_received", MAIL, mine=False, prompt="an email from a person sent to me directly (To/CC)"),
    _k("mail_notification", MAIL, mine=False, prompt="an automated email"),
    _k("mail_invite", MAIL, mine=False, prompt="a meeting invitation email"),
    _k("mail_calendar_reply", MAIL, mine=False, prompt="my accept/decline reply to an invitation"),
    # calendar
    Kind("meeting", CALENDAR, "meeting"),
    # tracker
    _k("issue_created", TRACKER, prompt="I created the issue"),
    _k("issue_change", TRACKER, prompt="I changed fields/status (status_change=true: I changed the status)"),
    _k("issue_comment", TRACKER, prompt="my comment on an issue"),
    _k("issue_activity", TRACKER, mine=False, prompt="others changed/commented an issue of mine"),
    # code review
    _k("pr_opened", CODE_REVIEW, prompt="I opened (or reopened) a PR"),
    _k("pr_merged", CODE_REVIEW, prompt="I merged a PR"),
    _k("pr_closed", CODE_REVIEW, prompt="I closed/declined a PR without merging"),
    _k("pr_updated", CODE_REVIEW, prompt="I edited a PR"),
    _k("pr_push", CODE_REVIEW, prompt="I pushed new commits to a PR"),
    _k("pr_approved", CODE_REVIEW, prompt="I approved a PR"),
    _k("pr_review", CODE_REVIEW, prompt="my review (changes requested / commented / unapproved)"),
    _k("pr_review_comment", CODE_REVIEW, prompt="my inline review comment"),
    _k("pr_comment", CODE_REVIEW, prompt="my comment in a PR conversation"),
    _k("pr_activity", CODE_REVIEW, mine=False, prompt="others' activity on a PR I'm involved in"),
    # wiki
    _k("page_edit", WIKI, prompt="I edited a page"),
    _k("page_comment", WIKI, prompt="my comment on a page"),
    _k("page_activity", WIKI, mine=False, prompt="a page I contributed to changed (not proof of my edit)"),
    # vcs
    Kind("commit", VCS, "commit", prompt="my commit"),
    _k("vcs_push", VCS, prompt="a push to a remote"),
    _k("vcs_ref", VCS, prompt="a branch/tag created or deleted"),
    _k("vcs_release", VCS, prompt="a release"),
    # AI sessions
    _k("ai_session", AI),
    # browser: meta.site = provider of the page, meta.page = its id there
    _k("issue_view", BROWSER, target_cls=TRACKER, prompt="I opened an issue page"),
    _k("pr_view", BROWSER, target_cls=CODE_REVIEW, prompt="I opened a PR page"),
    _k("page_view", BROWSER, target_cls=WIKI, prompt="I opened a wiki page"),
    Kind("view", BROWSER, "view", prompt="I opened a work page (user-defined rule)"),
    # presence: when I was at the computer (a cross-check of active time, not an action)
    Kind("presence", PRESENCE, "presence", mine=False,
         prompt="when I used the computer (keyboard/mouse stretches); a check of my active time, not work by itself"),
]}


def kinds(*roles: str, cls: str | None = None) -> set[str]:
    """Kind names of a class (and, if given, roles)."""
    return {k.name for k in KINDS.values() if (cls is None or k.cls == cls) and (not roles or k.role in roles)}



# What a provider puts in Event.meta so the core understands its events without provider code
# (entities.py class defaults, stats, the period report). "a|b": either field.
META = {
    TRACKER: {"issue": "issue key/id (ABC-12)", "status": "workflow status after my change (tickets)",
              "status_change": "true when I changed the status", "action": "closed/reopened/…"},
    CODE_REVIEW: {"repo": "project/repo", "number|pr": "PR number", "action": "raw action (opened, MERGED, …)",
                  "author": "PR author (others' activity)"},
    MESSENGER: {"chat_id": "chat id (entity key)", "chat": "chat title"},
    MAIL: {"sender|recipients": "who", "unread": "true: received and not opened"},
    CALENDAR: {"attendance": "attended | not_attended | unknown", "call_minutes": "real call length"},
    VCS: {"repo": "repository", "branch": "branch (issue keys in it are mentions)"},
    WIKI: {"page": "page id", "space.key": "space"},
    AI: {"session_id": "session id", "spans": "[[start, end], …] when the agent ran",
         "my_spans": "[[start, end], …] my time in it (around my prompts)", "automated": "started without me",
         "agent_writes": "[[ts, provider, command], …] writes the agent made"},
    BROWSER: {"site": "provider of the page", "page": "id of the page there (ABC-12, org/repo#5)",
              "dwell_min": "minutes on the page"},
    PRESENCE: {"spans": "[[start, end], …] keyboard/mouse use", "asleep": "[[start, end], …] computer asleep"},
}
# The entity role a class's events are about (Provider.entity_types), for the class default hooks.
SUBJECT_ROLES = {TRACKER: ("ticket", "issue"), CODE_REVIEW: ("pr",), MESSENGER: ("chat",)}
STATE_ROLES = {"merged": "merged", "closed": "closed"}  # code-review roles that set the PR's state
