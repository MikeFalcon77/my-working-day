# mwd — "my working day"

`mwd` collects what you did on a chosen day: meetings, chats and mail, commits, PRs, tracker issues
(Jira, YouTrack, GitHub), AI agent sessions. The result is an interactive HTML report: what is done, what is in progress, where
the time went, and what conclusions follow from it.

**Principle: collection and all numbers are deterministic.** The model (Claude Sonnet or Codex) only writes
the summary text on top of data that is already counted. Every item in the summary links to real events;
links to events that do not exist are dropped.

Everything runs locally, on your machine. Data goes only to Claude/Codex for the summary, and to the
servers (REST API or MCP) it is collected from.

---

## Installation

### Before you start

| What | Why | How |
|---|---|---|
| macOS or Linux | The path to Chrome history is found automatically (on Linux: `~/.config/google-chrome` or `chromium`) | — |
| [Claude Code](https://claude.com/claude-code) signed in with **claude.ai** | MCP sources and the summary | `curl -fsSL https://claude.ai/install.sh \| bash`, then `claude auth login` |
| **Microsoft 365** connector in claude.ai | Teams, Outlook, calendar | claude.ai → Settings → Connectors → Microsoft 365 → Connect |
| GitHub CLI | GitHub | `brew install gh` (Linux: the `gh` package from the GitHub CLI repository), then `gh auth login` |
| Access to Jira / Confluence / Bitbucket (optional) | Issues, pages, PRs | REST API with a token **or** an MCP server; VPN only if the server is internal. See [Jira, Confluence, Bitbucket](#jira-confluence-bitbucket) |
| Codex CLI (optional) | Codex sessions; summary through Codex | `brew install codex && codex login` |
| Telegram API (optional) | Telegram | see [Telegram](#telegram) |
| YouTrack CLI (optional) | YouTrack | `install.sh` offers it (`brew install jetbrains/utils/youtrack`), then `youtrack auth login <address>`. See [YouTrack, Zulip](#youtrack-zulip) |
| Zulip API key (optional) | Zulip | a `zuliprc` file, see [YouTrack, Zulip](#youtrack-zulip) |

### Install from the archive

Download `mwd-<version>.zip` from the [latest release](https://github.com/MikeFalcon77/my-working-day/releases/latest)
(the repository is private, so you need access to it), or with the GitHub CLI:

```bash
gh release download --repo MikeFalcon77/my-working-day --pattern 'mwd-*.zip'
```

You can also build the archive from source: `./packaging/build-dist.sh` (see [Development](#development)).
Then unpack it and run the installer:

```bash
unzip mwd-0.3.0.zip && cd mwd-0.3.0
./install.sh
```

`install.sh` does the following:
1. installs [uv](https://docs.astral.sh/uv/) if it is missing (it asks first);
2. installs `mwd` as a standalone tool (`~/.local/bin/mwd`, with its own Python 3.12), with the
   Telegram and Zulip libraries (`zulip` 0.9.1);
3. offers to install the [YouTrack CLI](https://github.com/JetBrains/youtrack-cli) if it is missing
   (Homebrew, otherwise JetBrains' install script into `~/.local/bin`);
4. runs `mwd init`, the first-time setup.

Install without the script:

```bash
uv tool install --python 3.12 "mwd[telegram,zulip] @ ./mwd-0.3.0-py3-none-any.whl"
mwd init
```

To update, do the same with the new `.whl` (`install.sh` reinstalls with `--force`; your settings
are kept). To uninstall: `uv tool uninstall mwd`.

### First-time setup: `mwd init`

It asks questions and fills in what it can find by itself: name and email from `git config`, login from `gh`,
the system time zone, folders with repositories, installed tools. The result is the file
`~/.config/mwd/personal.yaml`. After that:

- for Jira, Confluence and Bitbucket it asks for the address, the access method (`api` or `mcp`) and whether a VPN is needed;
- for `access: api` it adds empty token variables to `~/.config/mwd/.env` (`MWD_JIRA_TOKEN` …);
- for `access: mcp` it offers to add the MCP servers to Claude Code. You need to sign in to them once:
  run `claude`, command `/mcp` → server → Authenticate;
- if Telegram is chosen, it adds variables for the keys to `~/.config/mwd/.env`.

Check:

```bash
mwd doctor
```

---

## Running

```bash
mwd run --open                         # report for today and open it in the browser
mwd run --date yesterday --open
mwd run --date 2026-11-10
mwd run --refresh jira,m365            # re-collect only these sources, the rest from cache
mwd run --from-cache --llm codex       # new summary without collecting again
mwd run --sources git,github --llm none
mwd run --yes                          # no questions (cron/scheduler)
mwd doctor                             # check the environment and sources
mwd telegram-chats --days 7            # which Telegram chats are counted and why
mwd probe jira                         # tools of an MCP server (diagnostics)
mwd week --open                        # report for the current week (Mon–Sun)
mwd week --date 2026-11-04             # for the week that contains this date
mwd month --open                       # for the current month
mwd period --from 2026-11-02 --to 2026-11-12
mwd db info                            # what is stored in the history
```

By default, reports are saved to `~/.local/share/mwd/reports/<date>.html`, and the cache to
`~/.local/share/mwd/data/<date>/` (raw source responses, events, metrics, model input and output).
You can change the paths in `personal.yaml` (`report.dir`, `report.data_dir`).

Two runs for the same day cannot happen at the same time: the second one says right away that collection is already running.

### History and weekly/monthly reports

Each `mwd run` adds the day to a local SQLite database `<data_dir>/mwd.db` (readable only by the
owner). The database is a **derived index**: the source of truth is the day caches, and `mwd db rebuild`
rebuilds it from them completely. Days collected before history existed are picked up by
`mwd db import` (or automatically on the first `mwd week`).

What history gives you:
- **Links between days.** Entities are taken from events deterministically, only by exact keys:
  Jira issues (only from real projects), GitHub PRs and issues, Bitbucket PRs, repositories,
  Teams/Telegram chats, meeting series, AI agent sessions. Two entities are linked if they appear in
  the same event: PR ↔ the agent session it was commented from; PR ↔ Jira key from the branch;
  chat ↔ PR that was linked there.
- **Period report** (`mwd week`, `mwd month`, `mwd period`):
  - charts by day: my active time, meetings, agents time (and without me), time at the Mac, messages, actions in my own and other people's PRs, through
    an agent, context switches, working-day window against the usual hours;
  - averages per working day and Δ compared to the previous period of the same length. Days without data are "no data", not
    zero;
  - a table of PRs, issues and Jira with a heatmap by day (my actions, views, other people's activity),
    status, author, age and links;
  - loose ends: my open PRs and how many days I have not touched them, Jira issues I changed but did not close;
  - meeting series: how many times I attended, how many could not be verified;
  - the model's summary on top of these aggregates. Model links to entities that do not exist are dropped.
    The summary is cached in `<data_dir>/periods/` and is recalculated only when the data changes.

### AI tokens: where they went and whether any were wasted

The exact token usage of every session of the day is taken from Claude Code and Codex logs. Claude Code:
`message.usage` for each model request (repeats of the same request are merged) and subagents from
`<session>/subagents/`. Codex: `token_usage_record`, or `token_count` in older logs, plus the share of the
weekly limit. From tool outputs only the sizes are saved, not the content.

In the daily report this is a separate panel "🤖 AI: where the tokens went":
- **Cost in "units"** — weighted tokens, roughly the cost in plain input tokens. Cache read
  ×0.1, cache write ×1.25 (5 min) or ×2 (1 h), model output ×5; the weights are set in
  `[ai.weights]`. Raw tokens are shown next to it, but they are almost always cache reads: each agent step
  reads the whole context again.
- **What the cost went to.** Each model call is assigned to the kind of steps it made:
  research, editing, tests/build, git/PR, MCP servers, subagents, answer without tools.
- **What grew the context.** The new tokens of each call are split between what entered the context
  since the previous step: tool outputs, my prompts, model answers. Cache rebuilds and compaction are
  counted separately. The total is exact; the split by source is an estimate based on output size.
- **Sessions** (cost, cache hit, peak context, result) and **the most expensive requests**: a prompt
  plus everything the agent did until the next prompt.
- **Waste signals**, all deterministic:
  - the cache was built again — after a pause longer than the cache TTL or because the model changed;
  - steps with a context larger than `big_context_tokens`;
  - huge tool outputs;
  - the same file or command N times;
  - runs of errors, compactions, interruptions;
  - an expensive session with no files, PRs or writes.

These are candidates, not a verdict: research without edits can also be useful.

The model writes highlights and lowlights based on these numbers in "💡 Insights" with an "AI" badge. The period report
has the same panel for the whole period: by project, the most expensive sessions, how many times each signal fired.
The `AI tokens` and `cache hit` trends are shown with the other charts.

If you set `[ai.prices]` (USD per 1M tokens by model prefix), an estimate at API prices appears.
After you change the `[ai]` settings, re-collect the sessions: `mwd run --refresh claude_code,codex`.

### Checks before a run

Each `mwd run` and `mwd doctor` first checks the **environment**:
- `personal.yaml`: whether it is found and whether there are typos in the keys;
- Claude Code: installed, signed in, and signed in through claude.ai;
- Codex;
- git;
- whether the Jira / Confluence / Bitbucket servers are reachable (and the VPN, if it is marked as needed);
- write access to the data folder.

Then it checks the **sources**. Statuses: ✅ ready, ⚠️ ready with a warning, ❌ not ready, ⚪ turned off.
Each problem comes with a hint on what exactly to do:

```text
Environment:
  ✅ Personal settings ~/.config/mwd/personal.yaml
  ❌ Server access     jira.example.com:443 — DNS does not resolve
       → connect the VPN (needed for: jira)
Sources:
  ❌ Jira              server unreachable: DNS does not resolve
  ✅ GitHub            gh: ivanivanov
```

If some sources are not ready, `mwd run` asks: "Continue with N ready sources? [Y/n]". Without a
terminal (cron) it continues only with `--yes`. If no source is ready, it stops.

---

## Settings

| File | What is in it |
|---|---|
| `~/.config/mwd/personal.yaml` | **Personal**: who you are, which sources are on, the Telegram allowlist, Teams chats, your Jira projects, Bitbucket repos, git folders, report language. A template with all keys is [src/mwd/personal.example.yaml](src/mwd/personal.example.yaml) |
| `~/.config/mwd/.env` | Secrets: Jira / Confluence / Bitbucket tokens, Telegram API keys ([example](.env.example)) |
| [src/mwd/default_config.toml](src/mwd/default_config.toml) | Default technical settings, with no personal data and no server addresses: classification rules, limits |
| `~/.config/mwd/config.toml` | Technical overrides, if needed ([example](config.example.toml)) |

Order of precedence: `default_config.toml` < `config.toml` < `personal.yaml`. You can point to the files
explicitly: `mwd --personal path.yaml --config path.toml run`.

### Report language

The LLM summary is written in English by default. Set `report.language` in `personal.yaml` to get it in
another language, for example `ru` for Russian:

```yaml
report:
  language: ru
```

### Jira, Confluence, Bitbucket

Each service has its own block in `personal.yaml`: the address, the access method and whether a VPN is needed.

```yaml
jira:
  url: https://jira.example.com     # or https://example.atlassian.net
  access: api                       # api = REST API with a token; mcp = through an MCP server
  vpn: false                        # true = the server is only reachable through a VPN
  projects: [PROJ]
bitbucket:
  url: https://bitbucket.org        # Server/DC: https://git.example.com
  access: api
```

- **`access: api`** — direct REST API, no LLM. Supported: Jira Cloud and Server/Data Center,
  Confluence Cloud and Server/Data Center, Bitbucket Server/Data Center and Bitbucket Cloud. The token
  is stored in `~/.config/mwd/.env`, not in `personal.yaml`:
  - Server/Data Center — personal access token: `MWD_JIRA_TOKEN=…` (`bearer` auth);
  - Cloud (`*.atlassian.net`, `bitbucket.org`) — e-mail and API token: `MWD_JIRA_USER=…`,
    `MWD_JIRA_TOKEN=…` (`basic` auth).

  The server type and auth type are detected from the address; if needed, you can set them explicitly:
  `flavor: cloud|server`, `auth: basic|bearer`. To check: `mwd probe jira` shows who you are signed in as.
- **`access: mcp`** — when there is no direct API, but there is an MCP server with tools in the mcp-atlassian style
  (`jira_search`, `jira_get_issue`, `confluence_search`, `list_pull_requests` …). The address is `mcp_url`,
  the name in Claude Code is `mcp_server`. Calls go through Claude Code, which holds the server's OAuth.
- **`vpn: true`** only affects the hints from `mwd doctor`: if the server is unreachable, it will suggest
  connecting the VPN.

Rules for browser history (which Jira, Confluence, Bitbucket and YouTrack pages count as work)
are built from these addresses automatically.

### YouTrack, Zulip

```yaml
sources: {youtrack: true, zulip: true}
youtrack:
  url: https://example.youtrack.cloud   # links and browser history
  server: ""                            # a `youtrack instance list` alias; empty = the CLI's active instance
  projects: [PRJ]
  candidate_query: "for: me or reporter: me"   # others' activity on these issues is context; empty = only mine
  status_field: State                   # the field that holds the issue's state
zulip:
  zuliprc: ~/.zuliprc                   # the file with your API key
  include_groups: [dev team]            # channels that count; empty = every conversation where I wrote
  include_people: [bob]                 # 1:1 chats (e-mail name) when the allowlist is on
  include_incoming: false               # true: also others' messages in those conversations
```

- **YouTrack** is read through JetBrains' [`youtrack` CLI](https://github.com/JetBrains/youtrack-cli):
  sign in once with `youtrack auth login https://example.youtrack.cloud` (browser, or `--permanent` for a
  token). The CLI keeps the token in the OS keychain; `mwd` only runs read-only `youtrack raw /api/...`
  requests (`YOUTRACK_RO=1`). My field changes, comments and created issues come from the activity stream
  (`author=me`); others' changes on the issues found by `candidate_query` are context.
- **Zulip** is read with the official [`zulip`](https://github.com/zulip/python-zulip-api) package.
  Get the key file: Zulip → Personal settings → Account & privacy → API key → **Download zuliprc**, and
  save it as `~/.zuliprc` (or set `zulip.zuliprc`). Messages I sent that day, grouped by channel (the topic
  is kept) or DM. Announcements matching `broadcast_patterns` that I did not reply to are shown apart, as
  in Teams.

---

## Sources and how they are counted

| Source | From where | What counts as mine |
|---|---|---|
| Claude Code | `~/.claude/projects/**.jsonl` (+ subagents) | Sessions, the prompts I typed, changed files, when the agent ran, token usage |
| Codex | `~/.codex/sessions/**` | The same + share of the weekly limit |
| Mac activity (macOS) | `pmset -g log` | Not an action: when I used the keyboard/mouse and when the Mac slept (a check of my time) |
| Git | `git log --all --reflog --no-merges` in the folders from `git.roots` | Commits where I am the author (by author date) |
| GitHub | `gh api` | PRs, reviews, comments, issues (all 3 pages of events) |
| Teams / Outlook | Microsoft 365 MCP (through `claude -p`) | My messages, meetings with confirmed attendance, sent mail |
| Jira | REST API or MCP | Only my changes (changelog) and my comments |
| YouTrack | `youtrack` CLI | My field changes, comments and created issues (activity stream) |
| Confluence | REST API or MCP | Context; page views come from the browser |
| Bitbucket | REST API or MCP | My actions in PRs (approve, comment, merge, push) |
| Browser | Chrome history, work domains only | Which issues, pages and PRs I opened, and roughly how much time |
| Telegram | Telethon, chat allowlist | My messages in allowed chats |
| Zulip | `zulip` package, chat allowlist | My messages; optionally the rest of those conversations |

### Why MCP is "deterministic"

For MCP sources the config has a **fixed list of calls** with fixed arguments.
They are run by `claude -p` with the smallest model and access only to the needed tools. Data is
taken from the **raw tool responses**, not from the model's text. A result is accepted only if
the model called the tool with exactly the given arguments. Missed calls, throttling and connection
failures are retried with the same arguments.

### Key rules

- **Meetings.** For Teams, attendance is checked by the system event `callEnded` in the meeting chat:
  whether you are in the list of participants. Meeting minutes use the actual call time. Zoom cannot be
  verified: such meetings are marked "can't check" and counted separately. Future meetings are not
  counted.
- **Mail.** Only mail where you are a direct recipient (To/CC) is counted. Automated mail (no-reply,
  Jira, Bitbucket, Workday, HelpDesk…), invitations and replies to them are notifications and context.
  Unread mail means no time was spent on it.
- **Teams.** Microsoft Graph search is incomplete, so:
  - my messages are searched in one-hour windows;
  - the history of chats where I wrote in the last 14 days is read directly.

  A chat that search does not see at all is added to `teams.extra_chats` by its "Copy link" link.
  Announcements "for everyone" (`@everyone`, "Colleagues, …") go in a separate block and do not count as your
  time unless you replied within 3 hours.
- **Jira.** "Updated today" ≠ "changed by me". Only changelog entries and comments where you are the
  author are counted. The script reads issues with `update_history=false`, so your "Recently viewed" does not
  change.
- **Through an AI agent.** A comment, review or action in GitHub/Bitbucket/Jira is marked "🤖 via
  agent" if your Claude Code or Codex session has a matching record. The system, repository,
  action type, number and time are compared. The action still counts as yours.
- **Time.** My time and the agents' time are counted apart: an agent left running overnight is not my work day.
  - **My active time** is a deterministic union of intervals with no double counting:
    - in AI sessions, only the minutes around my own input: each prompt I typed, interrupt or answer to the
      agent's question is a window from 5 minutes before to 1 minute after it, and inputs less than 15 minutes
      apart join into one stretch (`[stats]` in the config);
    - confirmed calls, time on work pages, ~3 minutes per action.

    Prompts that came from a script, a workflow, a subagent report or a background task are not mine. Claude Code
    marks typed prompts (`origin: human`). Headless runs (`claude -p`, `codex exec`) and Codex subagents are
    *automated* sessions.
  - **Agents time** is the wall-clock time any agent ran. Next to it: agent time summed over parallel sessions and
    the part when the agents worked **without me**.
  - **At the Mac** is keyboard/mouse time from the macOS power log, as a check (it includes non-work use). While the
    Mac slept or its screen was off, desk actions (commits, PRs, issue changes) are taken as an agent's and do not
    count. Messages, mail and calls do, because they may come from the phone.
  - **Allocated (estimate)** is the model's estimate.

### Telegram

1. https://my.telegram.org → "API development tools" → create an app (any name,
   Platform: Desktop) → `api_id`, `api_hash`.
2. Put them in `~/.config/mwd/.env`: `MWD_TELEGRAM_API_ID=…`, `MWD_TELEGRAM_API_HASH=…`.
3. Run `mwd telegram-login` in a normal terminal: phone number, code from Telegram, 2FA password. The session
   is saved to `~/.config/mwd/telegram.session`, readable only by the owner.
4. In `personal.yaml`, turn on `sources.telegram` and set the allowlist:
   - `include_groups` — groups;
   - `people_from_repos` / `people_local_repos` — "project people" from GitHub and from commits;
   - `include_people` — specific people.

   Other chats are not loaded.

---

## Known limitations

- Teams shows whether a person was in a call, but not for how many minutes. The length of the whole call is used.
- Plain Teams calls without a calendar meeting are not available to the connector.
- Confluence search does not return the change time: pages are shown in the report, but not on the timeline.
- The GitHub Events API keeps only about the last 300 events. If the day is older than this window, your actions
  are rebuilt from the timeline of the PRs and issues you took part in (reviews, comments, merge,
  open and close). This is deterministic but slower: 1–2 minutes per day.
- Bitbucket sees only the repositories it finds: from `bitbucket.repos`, from links in the day's events and from
  session folders.
- Collecting Microsoft 365 takes 1–2 minutes (search windows, chat history, Graph limits).
- Sign-in to MCP servers in Claude Code expires over time. `mwd doctor` will show
  "needs sign-in": run `claude`, command `/mcp` → server → Authenticate.
  REST API tokens can also expire: `mwd doctor` will show "wrong or expired token".
- In PR history, Bitbucket Cloud does not tell a push apart from other edits: they show up as "updated".
- The YouTrack and Zulip adapters follow the vendors' API documentation and are tested against hand-written
  answers in the documented shape, but have not yet been run against a live server. Zulip servers before 12.0 are
  read by paging back from the newest message, which is slower for days long ago.
- macOS keeps its power log for about a week, so Mac activity exists only for days collected within that week:
  run mwd daily. Without it, my time is still counted from my own actions.
- My time inside AI sessions is estimated from my inputs. Long reading of an agent's answer or a review in the
  IDE without a prompt counts only the minutes before the next prompt.
- The working-day boundary is set in `me.day_starts_at`. For example, with `05:00`, work before 5 a.m.
  belongs to the previous day. Usual working hours are set in `me.usual_hours`, and insights
  point out only deviations from them.

---

## Development

```bash
uv sync --extra telegram --extra zulip --group dev
uv run --group dev pytest
uv run mwd run --open          # from source
uv build                       # dist/*.whl and *.tar.gz
./packaging/build-dist.sh      # install archive: dist/mwd-<version>.zip
```

Releasing:
1. Bump `__version__` in `src/mwd/__init__.py`, commit and push to `main`.
2. Publish a release with the matching tag: GitHub → Releases → **Draft a new release** → tag `v<version>`
   (create it on `main`) → **Generate release notes** → **Publish release**; or from a terminal:
   `gh release create v<version> --generate-notes`.
3. The `Release` workflow checks that the tag matches `__version__`, runs the tests, builds the archive and
   attaches `mwd-<version>.zip` and the wheel to the release (a few minutes).

A draft does not start the workflow (only publishing does). If the workflow fails, the release stays
without files: fix the problem, then delete the release and its tag and publish again.

Layout: `src/mwd/collectors/` — one collector per source, each with its `PROVIDER`; `sources/` —
source classes and the provider registry; `mcp_gateway.py` — runs the fixed MCP calls; `rest_api.py` —
the same calls through the Jira, Confluence and Bitbucket REST API; `stats.py` — metrics; `linking.py` —
links actions to AI sessions; `summarize.py` — model input and output; `report/` — HTML.

### Adding a source

The core (stats, history graph, prompt, reports, `mwd doctor`) never checks source names. It reads
the meaning of each event from its **class** and **role** (`src/mwd/sources/classes.py`). The classes are:

- Messenger
- Mail
- Calendar
- Tracker
- Code review
- Wiki
- VCS
- AI sessions
- Browser

A source is a **provider** (`src/mwd/sources/provider.py`): one connection that can emit several
classes. For example, Microsoft 365 emits Mail, Calendar and Messenger events.

`collectors/youtrack.py` (Tracker) and `collectors/zulip.py` (Messenger) are small examples. To add one:

1. Write `src/mwd/collectors/<name>.py`. It needs:
   - `collect(day, src, cfg) -> SourceResult`;
   - a `PROVIDER = Provider(...)` that lists the kinds it emits. Kinds belong to classes, not
     products, so pick them from `KINDS` in `classes.py`: a YouTrack issue update is `issue_change`, a
     Zulip message is `msg_sent` / `msg_received`. Set `agent_kinds` to the kinds an AI agent may have
     posted (e.g. `{"issue_change", "issue_comment"}`).

   Fill `Event.meta` as the class contract `META` in `classes.py` says: `issue`, `status`,
   `chat_id`/`chat`, `repo` + `number`, and so on. Then entities, stats, the prompt rules and the
   period report work with no extra code. Shared helpers build events in the class shape:
   `tracker_common.issue_events` (an issue's changes and comments -> `issue_change` / `issue_comment` /
   `issue_activity`) and `messenger_common` (`ChatPolicy` allowlist, `message_event`, `classify_broadcasts`).
2. Add the module name to `MODULES` in `src/mwd/sources/__init__.py`.
3. Put settings in `Provider.defaults` (or a `[sources.<name>]` block in `default_config.toml`) and
   `personal.yaml` keys in `Provider.personal_keys`. A REST/MCP service sets `service=True`, which gives
   it `url` / `access` / `vpn` / … and the generic `mwd doctor` check. Its REST adapter goes in `api_client`
   (a `RestAPI` subclass with `whoami`).

Hooks are optional and only needed when the class defaults don't fit:

- `subject`, `view_subject`, `mentions` — entity keys;
- `check` — the `mwd doctor` check;
- `commands` — extra CLI commands;
- `agent_commands` / `agent_mcp` — recognising AI-agent writes;
- `init_question` / `init_details` — `mwd init`.

`tests/test_sources.py` registers a fake tracker and a fake messenger and checks they flow through everything;
`tests/test_adapters.py` runs the YouTrack and Zulip adapters against a fake `youtrack` CLI and a fake Zulip
client. A source can also lean on an existing client: YouTrack runs JetBrains' CLI (`requires_bin`, its own
`check`), Zulip uses the `zulip` package (an optional dependency in `pyproject.toml`).
