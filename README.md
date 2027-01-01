# Slack Agent Bridge

A minimalist, local-first Slack bot that bridges Slack threads to local coding
agents. DM the bot or `@mention` it in a channel; each Slack thread is bound to
one agent and to a persistent CLI session, so follow-up replies keep their
context.

- **No public URL, no ngrok.** Slack Bolt runs in **Socket Mode**.
- **Multiple agents, multiple harnesses.** Configure any mix of `agy`
  (Antigravity), `claude`, `codex`, `opencode`, and `hermes` in `agents.json`.
- **Local state only.** A small SQLite database maps Slack threads to agent
  sessions and de-duplicates Slack retries.
- **Never blocks the Slack listener.** Events are acknowledged immediately and
  agent CLIs run in a background thread pool, serialized per thread.
- **Fail-closed allowlist.** Only Slack user IDs in `ALLOWED_SLACK_USER_IDS`
  can use the bot. Peer Slack bots are blocked by default and can be enabled
  channel-only via `ALLOWED_BOT_USER_IDS`, per-agent `allowed_bots`, and a
  per-thread `MAX_BOT_TURNS` loop guard.
- **Chunked, fenced-code-safe replies.** Long answers are split at 3,000
  characters by default, closing and reopening code fences across chunks.

## Files

| File | Purpose |
| --- | --- |
| `manifest.json` | Slack app manifest to paste into `api.slack.com/apps`. |
| `app.py` | Bot entrypoint and all modular components (config, SQLite store, harness adapters, bridge worker). |
| `agents.example.json` | Example multi-agent configuration. Copy to `agents.json` and edit. |
| `requirements.txt` | `slack-bolt` and `python-dotenv`. |
| `.env.example` | Environment template. Copy to `.env` and fill in. |
| `tests/test_app.py` | Unit tests (stdlib `unittest`; CLIs are mocked at the subprocess boundary). |

## How it works

```
Slack (Socket Mode WebSocket)
        │  app_mention / message.im
        ▼
Slack Bolt listener ──► allowlist + de-dupe + route agent + bind thread (SQLite)
        │  returns immediately (well under Slack's 3 second ack window)
        ▼
Background worker thread
        │  1. add ⏳ reaction to the triggering message (or "Thinking…" placeholder)
        │  2. wait in the Slack thread's FIFO queue (one active turn per thread)
        │  3. load session id for (team, channel, root thread_ts, agent)
        │  4. run harness CLI with cwd=agent workspace and prompt on stdin
        │  5. save session id, escape + chunk reply, post chunks in the same thread
        │  6. remove ⏳ reaction (or swap to ⚠️ on error and post a brief error)
        ▼
Same Slack thread (thread_ts = root message ts)
```

- For a **top-level channel `@mention`**, the message's `ts` becomes the thread
  root. The bot replies with `thread_ts` set to that `ts`, creating the thread.
- For a **top-level DM**, the bot also replies in a thread anchored at the DM
  message's `ts`, so DMs have the same thread/session semantics as channels.
- Replies inside an existing thread use that thread's root `thread_ts`.
- A new top-level message starts a new thread and a new agent session.

## Slack setup (from the manifest)

You need permission to create apps in your Slack workspace.

### 1. Create the Slack app from `manifest.json`

1. Open <https://api.slack.com/apps> and click **Create New App**.
2. Choose **From an app manifest**, pick your workspace, and click **Next**.
3. Switch to the **JSON** tab if needed and paste the entire contents of
   [`manifest.json`](manifest.json). Click **Next**, review, and click **Create**.
4. Open **OAuth & Permissions** (left sidebar) and confirm the bot scopes:
   - `app_mentions:read`
   - `assistant:write`
   - `chat:write`
   - `im:history`
   - `im:read`
   - `im:write`
   - `reactions:write` — additional scope used for the `hourglass_flowing_sand`
     acknowledgement reaction. If you remove it, the bot automatically falls
     back to posting a temporary "Thinking…" message instead, using only
     `chat:write`.
5. Click **Install App** (or **Install to Workspace**), review the permissions,
   and click **Allow**.
6. Copy the **Bot User OAuth Token** (`xoxb-...`). This is `SLACK_BOT_TOKEN`.

The manifest already enables Socket Mode, interactivity, the `app_mention` and
`message.im` bot events, the App Home **Messages tab** (`features.app_home` with
`messages_tab_enabled: true`, required for users to DM the app), and the required
scopes. No Request URL is needed. If you already installed an earlier manifest
without `features.app_home`, update **App Manifest** and reinstall the app.

### 2. Generate the Socket Mode app-level token

1. In your app's dashboard, open **Basic Information**.
2. Scroll to **App-Level Tokens** and click **Generate Token and Scopes**.
3. Name it (for example `slack-agent-bridge-socket`), click **Add Scope**, and
   select **`connections:write`**.
4. Click **Generate**, then copy the token (`xapp-...`). This is
   `SLACK_APP_TOKEN`. It is different from the bot token.

### 3. Find your Slack member ID

The bot ignores everyone who is not on the allowlist.

1. In Slack, click your avatar → **Profile**.
2. Click **More (...)** → **Copy member ID** (it starts with `U` or `W`).
3. Put the ID(s) in `ALLOWED_SLACK_USER_IDS`, comma-separated. You can paste
   `<@U...>` mentions too; the bot normalizes them. These users can also be
   `@mentioned` by agents in replies (so an agent can ping someone who can
   ping it). To let agents mention additional users who may **not** chat with
   the bot, list their IDs in the optional `MENTIONABLE_USER_IDS`.

### 4. Invite the bot where you want to use it

- **DM:** in Slack's left sidebar, find **Apps** → **Agent Bridge** (the bot
  display name from the manifest), or search for it and open a DM.
- **Channel:** `/invite @Agent Bridge` in the channel. The bot only receives
  `app_mention` events in channels it has been invited to.

> Note: `assistant:write` is included in the manifest as requested, but the app
> intentionally does not enable Slack's AI Assistant pane (`assistant_view`) or
> subscribe to `assistant_thread_*` events. DMs use the normal Messages surface.

## Local installation

Requirements: Python 3.11+, and at least one agent CLI installed and logged in
(`agy`, `claude`, `codex`, `opencode`, or `hermes`) on the machine running the
bot.

```bash
cd /path/to/slack-agent-bridge

python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
chmod 600 .env
# Edit .env: SLACK_BOT_TOKEN, SLACK_APP_TOKEN, ALLOWED_SLACK_USER_IDS

cp agents.example.json agents.json
# Edit agents.json: set each agent's workspace, optional model/sandbox/options
```

`agents.example.json` points every agent at `~/projects/your-project`; change
those paths to real directories that exist on this machine. The bot validates
the config at startup and fails with a clear message if a workspace or CLI
binary is missing.

### Run it in the foreground

```bash
cd /path/to/slack-agent-bridge
source .venv/bin/activate
python app.py
```

`app.py` loads `.env` with `python-dotenv`, so sourcing `.env` manually is not
required. Startup logs show the loaded agents, database path, bot user ID, and
default agent.

### Quick smoke test

1. DM the bot: `Reply with exactly: pong`.
2. You should immediately see an ⏳ (`hourglass_flowing_sand`) reaction on your
   message, then the reply in a thread under it, and the reaction disappears.
3. Reply in that same thread: `What did you just say?` — the agent should
   resume the same session.
4. Mention it in an invited channel: `@Agent Bridge agent:claude explain this repo`.
5. Send only `@Agent Bridge` (or an empty DM) to get a help message listing the
   configured agents.

## Using the bot and routing agents

After stripping the bot's own `<@BOT_ID>` mention, the bot resolves the agent in
this order:

1. **Explicit directive** `agent:<name>` immediately after the bot's
   `@mention` (even when prose precedes `@Agent Bridge`) or at the start of the
   message (for DMs):
   Example: `agent:codex fix the failing test` or
   `Done — @Agent Bridge agent:agy run the checks`.
   - If the thread was already bound to another agent, the thread binding is
     switched to this agent. Each agent keeps its own session row for the
     thread, so switching back to an earlier agent resumes that agent's session.
   - An unknown name produces a warning in the thread with the available names.
2. **Existing thread binding** (the common case for follow-up replies).
3. **Channel route**: the Slack channel ID listed in an agent's `channels`
   array in `agents.json`.
4. **`default_agent`** from `agents.json`.

Examples:

| Where | Message | Agent used |
| --- | --- | --- |
| Channel `C_ROUTED` (listed under `claude.channels`) | `@Agent Bridge review this diff` | `claude` |
| Any other channel (default `antigravity`) | `@Agent Bridge hello` | `antigravity` |
| Follow-up in that thread | `@Agent Bridge and then?` | same agent as the thread |
| DM | `agent:codex write a test` | `codex` |
| DM follow-up in that thread | `run it` | `codex` (thread stays bound) |
| Channel `C_ROUTED` | `@Agent Bridge agent:opencode explain` | `opencode` (switches that thread) |

Prompts are forwarded with the bot mention removed, one separator whitespace
character consumed, Slack's HTML entities unescaped, and Slack auto-link
wrappers unwrapped: `<https://x>` becomes `https://x`, `<url|label>` becomes
`label (url)` when the label differs from the URL, and just the label when it is
the same URL/domain (for example `<http://name|name>` becomes `name`).
Indentation inside the prompt (pasted Python, YAML, diffs) is preserved. The
bridge prepends a short fixed Slack-formatting note to every agent prompt
telling the agent that replies are posted as Slack `mrkdwn` (not CommonMark),
listing the supported subset (`*bold*`, `_italic_`, `~strikethrough~`,
`` `inline code` ``, fenced code blocks with a language tag, and plain lists),
asking for bare URLs instead of `[label](url)` links, Markdown headings, tables,
or images, and noting that `<`, `>`, and `&` are escaped in replies (so only
allowlisted peer-bot `<@USER_ID>` mentions are emitted when a bot-turn note
requests them). Messages from non-allowlisted bots, edits/deletions and other
non-prompt subtypes, duplicates, and unauthorized users are ignored. A prompt that literally starts with
`agent:<word>` is always interpreted as a directive; reword it if you do not mean
to select an agent.

### Bot-to-bot chats (channels only)

By default, all bot messages are ignored. To let specific peer Slack bots (such
as `@Hermes`) chat with `@Agent Bridge` in channels where you can monitor them:

1. Set `ALLOWED_BOT_USER_IDS` in `.env` to the comma-separated Slack bot **user
   IDs** (the `U...` / `W...` IDs used in `<@U...>` mentions, not `B...` bot
   IDs).
2. Optionally tune `MAX_BOT_TURNS` in `.env` (default `10`, range `0`–`100`;
   `0` disables bot-to-bot chat). After that many consecutive bot-triggered
   turns in a thread, the bridge posts a single pause notice (with no peer
   mention) and ignores further bot messages until a human replies in the thread.
3. Control who can chat with whom using optional `allowed_bots` per agent in
   `agents.json`:
   - Omitted: inherits `ALLOWED_BOT_USER_IDS`.
   - `[]`: disables bot-to-bot chat for that agent.
   - `["U099HERMES"]`: only those bots (intersected with `ALLOWED_BOT_USER_IDS`)
     can invoke that agent and be mentioned back by it.

Guardrails:

- **Channels only:** bot messages in DMs (`im`) and group DMs (`mpim`) are
  always dropped, and peer bot mentions are never unescaped in DMs. Human users
  in `ALLOWED_SLACK_USER_IDS` can still DM the bridge normally.
- **Selective mention passthrough:** `escape_slack_text` still escapes
  `<!channel>`, fake links, and any unknown `<@U...>` mentions. Canonical
  `<@USER_ID>` mentions are restored for users in `ALLOWED_SLACK_USER_IDS`
  (in channels and DMs), users in the optional `MENTIONABLE_USER_IDS`
  (channels and DMs; mention-only, they cannot chat with the bot), and the
  active agent's effective allowed peer bots in channel replies only.
- **Mention-based:** the app only subscribes to `app_mention` in channels, so
  the peer bot must mention `<@AGENT_BRIDGE_ID>` and allow `@Agent Bridge` on
  its own side. Each incoming bot turn gets a short bridge note telling the
  agent which peer sent it, the current turn count (`turn/max`), and to include
  `<@PEER_ID>` only when replying.
- **Self-events and bot-flagged humans:** messages from this bot's own user ID
  are always dropped, and events carrying `bot_id` or `subtype: "bot_message"`
  always go through the bot rules even if that ID is also listed in
  `ALLOWED_SLACK_USER_IDS`.

`file_share` messages are accepted, but Slack attachments are **not downloaded or
forwarded**: if there is accompanying text, the bridge forwards it with a short
note telling the agent attachments were omitted; a file with no text gets a
reply explaining this. Messages marked "also send to channel"
(`thread_broadcast`) are processed normally in their thread.

## `agents.json` reference

```json
{
  "default_agent": "antigravity",
  "agents": {
    "antigravity": {
      "harness": "agy",
      "workspace": "~/projects/your-project",
      "description": "Antigravity (default)",
      "timeout_seconds": 600,
      "options": { "mode": "plan" }
    },
    "claude": {
      "harness": "claude",
      "workspace": "~/projects/your-project",
      "channels": ["C0123456789"],
      "options": { "model": "sonnet", "permission_mode": "dontAsk" }
    }
  }
}
```

Top-level keys:

- `default_agent` — required when more than one agent is configured; optional
  for a single agent.
- `agents` — object mapping agent names to definitions. Names must be lowercase
  letters, digits, `_`, or `-` (max 48 chars, starting with a letter/digit).

Each agent:

| Field | Required | Meaning |
| --- | --- | --- |
| `harness` | yes | One of `agy`, `claude`, `codex`, `opencode`, `hermes`. |
| `workspace` | yes | Directory used as the subprocess `cwd`; `~` and environment variables are expanded. Must exist. |
| `binary` | no | Executable name or absolute path. Defaults to the harness name. Use this for wrappers or for absolute paths under systemd/tmux with a minimal `PATH`. A wrapper must accept the same CLI arguments as that harness. |
| `description` | no | Shown in the bot's help message. |
| `channels` | no | List of Slack channel IDs routed to this agent for new threads. A channel can belong to only one agent. |
| `allowed_bots` | no | Optional list of Slack bot user IDs allowed to chat with this agent (and be mentioned back by it) in channels. Intersected with `ALLOWED_BOT_USER_IDS`. Omit to inherit `ALLOWED_BOT_USER_IDS`; set `[]` to disable bots for this agent. |
| `timeout_seconds` | no | Per-turn timeout in seconds (default `300`). On timeout the process group is killed. |
| `env` | no | Extra environment variables for the CLI subprocess (for example API base URLs). |
| `options` | no | Harness-specific options below. Unknown keys are rejected at startup to catch typos. |

All harnesses also accept `options.extra_args`: a list of extra CLI arguments
inserted before the prompt/stdin wiring. Advanced use only — the bridge's own
`--output-format`, `--json`, session/resume, and stdin flags must not be
overridden or output parsing will fail. Codex `extra_args` must also be valid
for both `exec` and `exec resume` because the same list is used on new turns and
follow-ups.

### Harness options

| Harness | Option | Type / values | Notes |
| --- | --- | --- | --- |
| `agy` | `model` | string | `--model` |
| | `mode` | `accept-edits`, `auto`, `plan` | `--mode` |
| | `effort` | `none`, `low`, `medium`, `high`, `xhigh`, `max` | `--effort` |
| | `agent` | string | `--agent` |
| | `add_dirs` | list of strings | `--add-dir` (relative paths resolve inside `workspace`) |
| | `dangerously_skip_permissions` | boolean | `--dangerously-skip-permissions` |
| `claude` | `model` | string | `--model` |
| | `permission_mode` | `acceptEdits`, `auto`, `bypassPermissions`, `manual`, `dontAsk`, `plan` | `--permission-mode` |
| | `effort` | `low`, `medium`, `high`, `xhigh`, `max` | `--effort` |
| | `add_dirs` | list of strings | `--add-dir` |
| | `dangerously_skip_permissions` | boolean | `--dangerously-skip-permissions` |
| `codex` | `model` | string | `--model` (new and resume) |
| | `sandbox` | `read-only`, `workspace-write`, `danger-full-access` | `--sandbox` (exec-level, so it applies to new turns and `resume`) |
| | `profile` | string | `--profile` (exec-level, applies to new turns and `resume`) |
| | `add_dirs` | list of strings | `--add-dir` (exec-level, applies to new turns and `resume`) |
| | `dangerously_bypass_approvals_and_sandbox` | boolean | `--dangerously-bypass-approvals-and-sandbox` (omits `--sandbox`) |
| `opencode` | `model` | string | `--model`, format `provider/model#variant` |
| | `agent` | string | `--agent` |
| | `auto` | boolean | `--auto` |
| | `title` | string | `--title` (new sessions only) |
| `hermes` | `model` | string | `--model` |
| | `provider` | string | `--provider` |
| | `reasoning` | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra` | `--reasoning` |
| | `max_turns` | positive integer | `--max-turns` |
| | `run_budget` | positive integer (seconds) | `--run-budget` |
| | `yolo` | boolean | `--yolo` |

If an option is omitted, that CLI's own default applies. For agents that need
to edit files or run commands, choose permissions deliberately: for example
`agy` `mode: "accept-edits"` or `"auto"`, `claude` `permission_mode:
"acceptEdits"`, `codex` `sandbox: "workspace-write"`, `opencode` `auto: true`.

**Heads-up on example defaults:** in `agents.example.json`, `agy` uses `plan`,
`claude` uses `dontAsk`, and `codex` uses `read-only`, which are conservative.
`opencode` with `auto: false` and `hermes` are **not filesystem sandboxes**:
headless OpenCode/Hermes turns can still edit files and run ordinary commands
under your OS user. Treat their `workspace`/OS account as the security boundary
(for example a dedicated user/container) if you need hard isolation.

## Verified CLI invocations

The adapters were inspected against, and smoke-tested end-to-end with, the CLIs
installed on this machine:

| Harness | Version | New session | Follow-up / resume | Session identity |
| --- | --- | --- | --- | --- |
| `agy` | `1.6.4` | `agy --no-server --output-format json --print=<prompt>` | `agy --no-server --conversation <id> --output-format json --print=<prompt>` | `conversation_id` from the JSON response |
| `claude` | `2.1.358` | `claude -p --output-format json --session-id <uuid>` + prompt on stdin | `claude -p --output-format json --resume <uuid>` + prompt on stdin | UUID generated by the bridge for new sessions |
| `codex` | `0.180.0` | `codex exec [OPTIONS] -` + prompt on stdin | `codex exec [OPTIONS] resume <thread_id> -` + prompt on stdin | `thread_id` from the `thread.started` JSONL event |
| `opencode` | `2.6.3` | `opencode run --standalone --session <ses_id> --format json` + prompt on stdin | same command with the stored `<ses_id>` | bridge generates `ses_<uuid hex>`; OpenCode creates it if missing |
| `hermes` | `1.0.7` | `hermes chat -Q --continue <slack-name> --create-if-missing --query-file -` + prompt on stdin | same command with the stored `<slack-name>` | bridge generates `slack-<uuid hex>` as a named session |

Implementation notes:

- Commands are executed directly (`shell=False`) with `cwd=agent.workspace`.
- Prompts are passed on stdin for every harness except `agy`, which has no
  stdin-prompt mode; `agy` gets the prompt attached as `--print=<prompt>` so a
  prompt starting with `-` is not mistaken for a flag.
- Child processes do not inherit `SLACK_*` variables,
  `ALLOWED_SLACK_USER_IDS`, `ALLOWED_BOT_USER_IDS`, or
  `MENTIONABLE_USER_IDS`.
- `codex` JSONL can contain non-fatal `item.completed` error items with
  `severity: "warning"` (for example config warnings); those are ignored. The
  final answer is the last `agent_message` with `phase: "final_answer"` (or the
  last `agent_message` if no phase is reported). Bare top-level `error` events
  are ignored if a final answer follows; `turn.failed` and `thread.failed` are
  always fatal.
- `codex` shared options (`--json`, `--skip-git-repo-check`, `--model`,
  `--sandbox`, `--profile`, `--add-dir`, bypass flag, `extra_args`) go **before**
  the `resume` subcommand. They are valid `codex exec` options and were verified
  live to preserve context and the configured read-only sandbox on a resumed
  turn; follow-ups therefore keep the same profile, model, writable dirs and
  policy as the first turn.
- `agy --no-server` and `opencode --standalone` keep each turn in an embedded /
  private server owned by the subprocess, so per-agent `env` applies and a
  timeout or shutdown kills the work instead of leaving a shared-server turn
  running.
- `opencode --format json` text parts are collected from `type: "text"` events.
- `hermes` writes its banners/resume/session info to stderr; stdout is only the
  final response, which the bridge captures.
- Failed or timed-out first turns still record a candidate session id when the
  adapter knows one (pre-generated ids for Claude/OpenCode/Hermes, or ids
  salvaged from partial agy/Codex stdout). Non-zero exits and timeouts preserve
  partial stdout/stderr so those ids and real Claude error messages are not
  lost. If a stored session later disappears (Claude "No conversation found
  with session ID" or Codex "No rollout found for thread id"), the bridge
  deletes that row and retries the same message once with a fresh session.
  Matching is limited to those harness-specific phrases so unrelated tool
  errors cannot reset a valid session.

## State database

Default path: `data/bridge.sqlite3` (override with `STATE_DB_PATH`). SQLite runs
in WAL mode with a busy timeout so concurrent workers can read/write safely.

Tables:

- `threads(team_id, channel_id, thread_ts, agent_name, created_at, updated_at)`
  — current agent binding for each Slack thread root.
- `sessions(team_id, channel_id, thread_ts, agent_name, harness, session_id,
  workspace, created_at, updated_at)` — persistent CLI session id per thread and
  agent. Rows survive bot restarts. The stored `harness` and `workspace` are
  checked before resuming: if you change either for an agent in `agents.json`,
  that agent starts a fresh session instead of reusing an incompatible one.
- `processed_messages(team_id, channel_id, message_ts, created_at)` — prevents
  Slack retries from running the same message twice.
- `bot_turns(team_id, channel_id, thread_ts, turn_count, updated_at)` — tracks
  consecutive bot-triggered turns per thread for `MAX_BOT_TURNS`; resets when a
  human posts in that thread.

Inspect state:

```bash
sqlite3 data/bridge.sqlite3 \
  "SELECT channel_id, thread_ts, agent_name, harness, session_id FROM sessions ORDER BY updated_at DESC LIMIT 10;"
```

To reset one thread (next message starts fresh sessions while the old CLI
history remains in the CLI's own session store):

```bash
sqlite3 data/bridge.sqlite3 \
  "DELETE FROM sessions WHERE channel_id = 'C0123456789' AND thread_ts = '1700000000.000100';
   DELETE FROM threads  WHERE channel_id = 'C0123456789' AND thread_ts = '1700000000.000100';"
```

## Running continuously

### tmux

```bash
cd /path/to/slack-agent-bridge
tmux new-session -d -s slack-agent-bridge -c /path/to/slack-agent-bridge
tmux send-keys -t slack-agent-bridge '.venv/bin/python app.py' Enter
tmux attach -t slack-agent-bridge      # Ctrl-b then d to detach
# Logs later:
tmux attach -t slack-agent-bridge
```

### systemd user service

Create `~/.config/systemd/user/slack-agent-bridge.service` (replace
`/home/you/slack-agent-bridge` with your checkout path):

```ini
[Unit]
Description=Slack Agent Bridge
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/you/slack-agent-bridge
EnvironmentFile=/home/you/slack-agent-bridge/.env
Environment=PYTHONUNBUFFERED=1
ExecStart=/home/you/slack-agent-bridge/.venv/bin/python /home/you/slack-agent-bridge/app.py
KillMode=mixed
TimeoutStopSec=20
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now slack-agent-bridge.service
journalctl --user -u slack-agent-bridge.service -f
```

To keep the service running after you log out, run
`loginctl enable-linger "$USER"` once.

`KillMode=mixed` sends SIGTERM only to `app.py`, letting the bridge cancel
queued turns and terminate its agent process groups itself; systemd then
SIGKILLs any remaining processes after `TimeoutStopSec`.

**PATH under systemd:** user services often have a smaller `PATH` than your
interactive shell (for example `~/.local/bin` and nvm's Node bin directory may
be missing). Use absolute paths for `binary` in `agents.json` — get them with
`command -v agy claude codex opencode hermes` — and, if the agents themselves
spawn tools such as `node`, add the needed directories to the unit:

```ini
Environment=PATH=/home/you/.local/bin:/home/you/.nvm/versions/node/v24.14.0/bin:/usr/local/bin:/usr/bin:/bin
```

The same applies to any tmux server started from a minimal environment.

## Security and guardrails

- **Secrets stay in `.env`.** No tokens or secrets are hardcoded in source or
  `manifest.json`. `.env` is gitignored; keep it `chmod 600`.
- **Allowlist is fail-closed.** Startup fails if `ALLOWED_SLACK_USER_IDS` is
  empty. Unauthorized users are ignored silently (logged locally) with no
  reaction or reply.
- **Slack tokens are not passed to agents.** Subprocess environments drop all
  `SLACK_*` variables, `ALLOWED_SLACK_USER_IDS`, `ALLOWED_BOT_USER_IDS`, and
  `MENTIONABLE_USER_IDS`.
  Keep the bot's `.env` and `agents.json` outside agent workspaces anyway,
  because agents run as your OS user and can read files your user can read.
- **Least-privilege agent permissions.** The bridge does not add permissive
  flags unless you configure them. Avoid `dangerously_*` options and Hermes
  `yolo` unless the machine/workspace is isolated and you trust every allowlisted
  Slack user.
- **Untrusted agent output is escaped for Slack.** `&`, `<`, and `>` in agent
  replies are HTML-escaped before posting, so Slack renders them literally
  instead of interpreting mentions (`<@U...>`, `<!channel>`), links
  (`<https://…|label>`), or broadcasts. Prompt-injected output cannot ping users
  or disguise links, and code containing `<`/`>` displays correctly. The
  exceptions are canonical `<@USER_ID>` mentions for users in
  `ALLOWED_SLACK_USER_IDS` or `MENTIONABLE_USER_IDS`, and for peer bots
  explicitly allowlisted for that agent in channel threads. Every agent prompt
  includes a bridge note stating that links render literally and that only
  permitted `<@USER_ID>` mentions are preserved.
- **No command injection through prompts.** Prompts are delivered as stdin or
  a single `argv` element; `shell=False` is always used.
- **Bounded execution and clean shutdown.** Each turn has a timeout (default
  300s); on expiry the child process group gets SIGTERM, then SIGKILL after a
  short grace period (even if the group leader already exited). CLI
  stdin/stdout/stderr use unlinked temporary files rather than pipes, so a
  detached descendant holding an output descriptor cannot block a worker or
  shutdown. `SIGINT`/`SIGTERM`/`SIGHUP` (SIGHUP is left ignored under `nohup`)
  stop new turns first, cancel queued turns and answer late messages with a
  "bridge is restarting, please resend" notice (swapping pending indicators to
  ⚠️), and terminate active CLI process groups. Signal handlers stay installed
  until cleanup completes, and a worker racing with shutdown cannot launch a
  CLI after termination begins. Each Slack thread has a FIFO queue drained by
  at most one worker, so follow-ups run in order and a busy thread cannot
  occupy the whole worker pool.
- **Slack rate limits are retried.** The WebClient uses a
  `RateLimitErrorRetryHandler` (5 attempts, honoring `Retry-After`) so a long
  multi-chunk answer does not fail halfway with `ratelimited`. Delivery failures
  are reported separately from agent failures.
- **Slack API scopes are minimal.** The only extra scope beyond the requested
  set is `reactions:write` for the acknowledgement reaction; removing it
  degrades cleanly to a temporary "Thinking…" message.
- **Failures are visible but concise.** A failed run removes ⏳, adds ⚠️, and
  posts a short error in the thread; full tracebacks stay in local logs. If a
  CLI session was purged, the stored row is dropped and the turn retries once
  from a fresh session.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Configuration error: ...` at startup | Read the message; it names the missing env var, invalid option, missing workspace, or CLI binary not on `PATH`. |
| `Slack auth.test failed` / `invalid_auth` | Recheck `SLACK_BOT_TOKEN` (`xoxb-...`) and reinstall the app after scope changes. |
| Socket Mode connection fails / `not_allowed_token_type` | `SLACK_APP_TOKEN` must be an app-level token (`xapp-...`) with `connections:write`, and Socket Mode must be enabled. |
| Nothing happens in a channel | Invite the bot (`/invite @Agent Bridge`), verify `ALLOWED_SLACK_USER_IDS` contains your member ID, and check the app has the `app_mention` event subscription. |
| Nothing happens in DMs, or Slack says messages to the app are turned off | Verify your member ID is allowlisted and `message.im` is subscribed. Confirm the manifest's `features.app_home.messages_tab_enabled` is `true` (update the app manifest and reinstall if needed), then open the app under **Apps** in Slack. |
| ⏳ never appears, "Thinking…" placeholder does | Token is missing `reactions:write`. Add the scope in the manifest/dashboard and reinstall; the fallback already keeps the bot working. |
| `missing_scope` in logs | Update scopes in the app dashboard and reinstall the app to the workspace. |
| Agent fails with `CLI not found` or auth errors when run as a service | Use absolute `binary` paths and set `PATH` in the unit; confirm the CLI is logged in as the same OS user that runs the service (`claude`, `codex`, `agy`, `hermes` auth is per-user). |
| Agent can read but not edit/run commands | Configure the harness's permission option (`mode`, `permission_mode`, `sandbox`, `auto`) as described above. |
| Replies show literal `**`/Markdown | Agents receive a Slack-formatting bridge note on every turn, but the bridge has no server-side Markdown converter. If an agent still emits CommonMark (`**bold**`, headings, tables, `[label](url)`), Slack displays it literally; switch harnesses with `agent:<other>` if one ignores the note. |
| Need a fresh session in an existing thread | Switch agent with `agent:<other>` or delete that thread's rows from `sessions`/`threads` (see State database). |

Logs go to stderr with timestamps. Set `LOG_LEVEL=DEBUG` for more detail,
including ignored duplicates/unauthorized users and reaction fallbacks.

## Tests

```bash
source .venv/bin/activate
python -m unittest discover -s tests -v
```

The suite covers config validation, SQLite thread/session/dedupe behavior,
mention stripping with indentation preservation, routing directives, multi-agent
routing and thread switching, reaction/placeholder acknowledgement, error
handling and dead-session reset, attachment/file-share handling,
Slack-formatting note injection across prompt paths, output escaping and
chunking with code fences, every harness adapter's argv and output parser,
manifest requirements (including the App Home Messages tab), per-thread FIFO
serialization, worker isolation, immediate acks when workers are busy, partial
stdout/session salvage, shutdown race/interruption notices, Slack link
unwrapping with preserved labeled URLs, non-empty chunking, and entity-safe
chunk splitting.
