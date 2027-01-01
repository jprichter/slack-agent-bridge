#!/usr/bin/env python3
"""Local-first Slack <-> coding-agent bridge.

Slack messages arrive over Socket Mode (no public URL required).  Each Slack
thread is bound to one agent and to a persistent CLI session for that agent.
Agent work runs in a background thread pool so Slack's 3-second event
acknowledgement window is never blocked.

Supported harnesses (verified against the CLIs installed on this machine):
  * agy      - Antigravity CLI
  * claude   - Claude Code
  * codex    - OpenAI Codex CLI
  * opencode - OpenCode
  * hermes   - Hermes Agent

See README.md for setup, the manifest, and per-harness configuration.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk import WebClient
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler

LOG = logging.getLogger("slack_agent_bridge")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SUPPORTED_HARNESSES: tuple[str, ...] = ("agy", "claude", "codex", "opencode", "hermes")

PENDING_REACTION = "hourglass_flowing_sand"
WARNING_REACTION = "warning"
DEFAULT_CHUNK_CHARS = 3000
MIN_CHUNK_CHARS = 500
MAX_CHUNK_CHARS = 4000
DEFAULT_TIMEOUT_SECONDS = 300.0
MAX_WORKERS = 4
DEFAULT_MAX_BOT_TURNS = 10
MAX_ALLOWED_BOT_TURNS = 100

_AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_DIRECTIVE_RE = re.compile(r"^\s*agent:([A-Za-z0-9_-]+)(?:[ \t]+|\r?\n|$)")
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")
_SLACK_LINK_RE = re.compile(r"<((?:https?://|mailto:)[^>|]+)(?:\|([^>]*))?>")
_SLACK_ENTITY_RE = re.compile(r"&(?:amp|lt|gt|quot|#39);")
_ESCAPED_USER_MENTION_RE = re.compile(
    r"&lt;@([A-Za-z0-9]+)(?:\|[A-Za-z0-9_.\- ]{0,80})?&gt;"
)
_USER_ID_TOKEN_RE = re.compile(r"^<@([A-Za-z0-9]+)(?:\|[^>]+)?>$")

# Slack message subtypes that still carry a user's prompt. Other subtypes
# (message_changed, message_deleted, channel_join, ...) are ignored.
_HANDLED_MESSAGE_SUBTYPES = frozenset({"file_share", "thread_broadcast"})
_ATTACHMENT_NOTE = (
    "\n\n[Bridge note: this Slack message included file attachment(s), which were "
    "not downloaded or forwarded. Ask the user to paste the relevant content or "
    "place the files in the workspace if needed.]"
)
_SLACK_FORMAT_NOTE = (
    "[Bridge note: your reply is posted to Slack as mrkdwn, not CommonMark. Use "
    "*single asterisks* for bold, _underscores_ for italic, ~tildes~ for "
    "strikethrough, `backticks` for inline code, fenced code blocks with a "
    'language tag for code, and plain "- " or "1. " lists. Do not use **bold**, '
    "Markdown headings, tables, images, or [label](url) links; write URLs bare. "
    'The bridge escapes "<", ">" and "&", so Slack link syntax and broadcasts '
    "show literally. Slack <@USER_ID> mentions are preserved only for users "
    "and allowlisted peer bots permitted to be mentioned; write one to ping "
    "them. Keep replies concise for a chat thread.]\n\n"
)

# Harness-specific text fragments that mean a stored CLI session no longer
# exists. Keep these narrow so an unrelated MCP/tool "session not found" error
# does not reset a valid thread session and repeat side effects.
_SESSION_MISSING_MARKERS = (
    "no conversation found with session id",  # Claude Code
    "no rollout found for thread id",  # Codex
    "no rollout found for conversation id",  # Codex variant
)

# Per-harness options accepted in agents.json. Anything else belongs in
# "extra_args" so typos are caught at startup rather than silently ignored.
_OPTION_TYPES: dict[str, dict[str, str]] = {
    "agy": {
        "model": "str",
        "mode": "str",
        "effort": "str",
        "agent": "str",
        "add_dirs": "str_list",
        "dangerously_skip_permissions": "bool",
    },
    "claude": {
        "model": "str",
        "permission_mode": "str",
        "effort": "str",
        "add_dirs": "str_list",
        "dangerously_skip_permissions": "bool",
    },
    "codex": {
        "model": "str",
        "sandbox": "str",
        "profile": "str",
        "add_dirs": "str_list",
        "dangerously_bypass_approvals_and_sandbox": "bool",
    },
    "opencode": {
        "model": "str",
        "agent": "str",
        "auto": "bool",
        "title": "str",
    },
    "hermes": {
        "model": "str",
        "provider": "str",
        "reasoning": "str",
        "max_turns": "int",
        "run_budget": "int",
        "yolo": "bool",
    },
}

_ENUM_OPTIONS: dict[str, dict[str, set[str]]] = {
    "agy": {
        "mode": {"accept-edits", "auto", "plan"},
        "effort": {"none", "low", "medium", "high", "xhigh", "max"},
    },
    "claude": {
        "permission_mode": {
            "acceptEdits",
            "auto",
            "bypassPermissions",
            "manual",
            "dontAsk",
            "plan",
        },
        "effort": {"low", "medium", "high", "xhigh", "max"},
    },
    "codex": {
        "sandbox": {"read-only", "workspace-write", "danger-full-access"},
    },
    "opencode": {},
    "hermes": {
        "reasoning": {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"},
    },
}

# ---------------------------------------------------------------------------
# Exceptions and small utilities
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """Raised when environment or agents.json configuration is invalid."""


class HarnessError(RuntimeError):
    """Raised when an agent CLI fails, times out, or returns unusable output."""

    def __init__(
        self,
        message: str,
        *,
        session_id: str | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
    ) -> None:
        super().__init__(message)
        # Set when the adapter knows a session was (or may have been) created,
        # so the bridge can remember it even if this turn failed.
        self.session_id = session_id
        # Partial stdout/stderr are kept so adapters can salvage a session id
        # from output emitted before a timeout or non-zero exit.
        self.stdout = stdout
        self.stderr = stderr


class SessionNotFoundError(HarnessError):
    """The CLI rejected a stored session id because it no longer exists."""


def _is_session_missing_text(text: str) -> bool:
    lowered = (text or "").lower()
    return any(marker in lowered for marker in _SESSION_MISSING_MARKERS)


# Subprocesses currently running, so shutdown can stop agent turns cleanly.
_ACTIVE_PROCESSES: set[subprocess.Popen] = set()
_ACTIVE_PROCESSES_LOCK = threading.Lock()
# Per-worker shutdown event so _run_cli can refuse to register a process that
# raced with BridgeService.close().
_RUN_CONTEXT = threading.local()


def _signal_process_group(proc: subprocess.Popen, sig: int) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass
    else:
        try:
            proc.terminate() if sig != signal.SIGKILL else proc.kill()
        except OSError:
            pass


def _terminate_active_processes(grace_seconds: float = 2.0) -> None:
    """Terminate every agent subprocess group (SIGTERM, then SIGKILL)."""
    with _ACTIVE_PROCESSES_LOCK:
        processes = list(_ACTIVE_PROCESSES)
    if not processes:
        return
    for proc in processes:
        _signal_process_group(proc, signal.SIGTERM)
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if all(proc.poll() is not None for proc in processes):
            break
        time.sleep(0.05)
    # Always SIGKILL the process group, even if the group leader already
    # exited: grandchildren in the same group may still hold stdout/stderr.
    for proc in processes:
        _signal_process_group(proc, signal.SIGKILL)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _short_error(text: str, limit: int = 800) -> str:
    """Collapse an error to a concise single-line Slack-friendly string."""
    cleaned = re.sub(r"\s+", " ", _strip_ansi(text or "")).strip()
    if len(cleaned) <= limit:
        return cleaned
    return "…" + cleaned[-limit:]


def _slack_error_code(exc: BaseException) -> str | None:
    response = getattr(exc, "response", None)
    if isinstance(response, Mapping):
        error = response.get("error")
        if isinstance(error, str):
            return error
    return None


def _expand_path(value: str, base: Path) -> Path:
    path = Path(os.path.expandvars(os.path.expanduser(value)))
    if not path.is_absolute():
        path = base / path
    return path.resolve()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    """Process-level settings loaded from the environment / .env."""

    slack_bot_token: str
    slack_app_token: str
    allowed_user_ids: frozenset[str]
    agents_config_path: Path
    state_db_path: Path
    max_workers: int = MAX_WORKERS
    chunk_chars: int = DEFAULT_CHUNK_CHARS
    allowed_bot_user_ids: frozenset[str] = frozenset()
    mentionable_user_ids: frozenset[str] = frozenset()
    max_bot_turns: int = DEFAULT_MAX_BOT_TURNS

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        values = os.environ if env is None else env
        bot_token = (values.get("SLACK_BOT_TOKEN") or "").strip()
        app_token = (values.get("SLACK_APP_TOKEN") or "").strip()
        allowed_raw = values.get("ALLOWED_SLACK_USER_IDS") or ""
        allowed_bots_raw = values.get("ALLOWED_BOT_USER_IDS") or ""
        mentionable_raw = values.get("MENTIONABLE_USER_IDS") or ""

        problems: list[str] = []
        if not bot_token:
            problems.append("SLACK_BOT_TOKEN is required (xoxb-...)")
        elif not bot_token.startswith("xoxb-"):
            problems.append("SLACK_BOT_TOKEN must be a bot token starting with 'xoxb-'")
        if not app_token:
            problems.append("SLACK_APP_TOKEN is required (xapp-...)")
        elif not app_token.startswith("xapp-"):
            problems.append("SLACK_APP_TOKEN must be an app-level token starting with 'xapp-'")

        allowed = _parse_allowed_user_ids(allowed_raw)
        if not allowed:
            problems.append(
                "ALLOWED_SLACK_USER_IDS must contain at least one comma-separated Slack user ID"
            )

        allowed_bots = _parse_allowed_user_ids(allowed_bots_raw)
        mentionable = _parse_allowed_user_ids(mentionable_raw)

        try:
            max_workers = int(values.get("MAX_WORKERS") or MAX_WORKERS)
            if not 1 <= max_workers <= 32:
                raise ValueError
        except ValueError:
            problems.append("MAX_WORKERS must be an integer between 1 and 32")
            max_workers = MAX_WORKERS

        try:
            chunk_chars = int(values.get("MESSAGE_CHUNK_CHARS") or DEFAULT_CHUNK_CHARS)
            if not MIN_CHUNK_CHARS <= chunk_chars <= MAX_CHUNK_CHARS:
                raise ValueError
        except ValueError:
            problems.append(
                f"MESSAGE_CHUNK_CHARS must be an integer between {MIN_CHUNK_CHARS} and {MAX_CHUNK_CHARS}"
            )
            chunk_chars = DEFAULT_CHUNK_CHARS

        max_bot_turns_raw = values.get("MAX_BOT_TURNS")
        try:
            max_bot_turns = (
                DEFAULT_MAX_BOT_TURNS
                if max_bot_turns_raw is None or not str(max_bot_turns_raw).strip()
                else int(str(max_bot_turns_raw).strip())
            )
            if not 0 <= max_bot_turns <= MAX_ALLOWED_BOT_TURNS:
                raise ValueError
        except ValueError:
            problems.append(
                f"MAX_BOT_TURNS must be an integer between 0 and {MAX_ALLOWED_BOT_TURNS}"
            )
            max_bot_turns = DEFAULT_MAX_BOT_TURNS

        if problems:
            raise ConfigError("; ".join(problems))

        return cls(
            slack_bot_token=bot_token,
            slack_app_token=app_token,
            allowed_user_ids=frozenset(allowed),
            agents_config_path=Path(values.get("AGENTS_CONFIG") or "agents.json").expanduser(),
            state_db_path=Path(values.get("STATE_DB_PATH") or "data/bridge.sqlite3").expanduser(),
            max_workers=max_workers,
            chunk_chars=chunk_chars,
            allowed_bot_user_ids=frozenset(allowed_bots),
            mentionable_user_ids=frozenset(mentionable),
            max_bot_turns=max_bot_turns,
        )


def _parse_allowed_user_ids(raw: str) -> set[str]:
    """Parse comma/newline separated IDs, accepting pasted <@U123> mentions too."""
    result: set[str] = set()
    for part in re.split(r"[,\n]", raw):
        item = part.strip()
        if not item:
            continue
        mention = re.fullmatch(r"<@([A-Za-z0-9]+)(?:\|[^>]+)?>", item)
        if mention:
            item = mention.group(1)
        result.add(item)
    return result


@dataclass(frozen=True)
class AgentConfig:
    """One named agent in agents.json."""

    name: str
    harness: str
    workspace: Path
    binary: str
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    options: Mapping[str, Any] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    channels: tuple[str, ...] = ()
    allowed_bots: tuple[str, ...] | None = None
    description: str = ""

    def option(self, key: str, default: Any = None) -> Any:
        return self.options.get(key, default)


@dataclass(frozen=True)
class BridgeConfig:
    """Parsed agents.json."""

    default_agent: str
    agents: Mapping[str, AgentConfig]
    channel_routes: Mapping[str, str]

    def agent_for_channel(self, channel_id: str) -> str:
        return self.channel_routes.get(channel_id, self.default_agent)


def load_bridge_config(path: Path, *, check_binaries: bool = True) -> BridgeConfig:
    """Load and validate agents.json."""
    path = Path(path).expanduser()
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read agents config {path}: {exc}") from exc
    try:
        raw = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    unknown_top = set(raw) - {"default_agent", "agents"}
    if unknown_top:
        raise ConfigError(
            f"{path}: unknown top-level key(s): {', '.join(sorted(unknown_top))}"
        )

    agents_raw = raw.get("agents")
    if not isinstance(agents_raw, dict) or not agents_raw:
        raise ConfigError(f"{path}: 'agents' must be a non-empty object")

    agents: dict[str, AgentConfig] = {}
    channel_routes: dict[str, str] = {}

    for raw_name, raw_agent in agents_raw.items():
        name = str(raw_name).strip()
        if not _AGENT_NAME_RE.fullmatch(name):
            raise ConfigError(
                f"{path}: agent name '{name}' must be lowercase letters, digits, '_' or '-' "
                "(max 48 chars, starting with a letter or digit)"
            )
        if not isinstance(raw_agent, dict):
            raise ConfigError(f"{path}: agent '{name}' must be an object")

        allowed_keys = {
            "harness",
            "workspace",
            "binary",
            "timeout_seconds",
            "options",
            "env",
            "channels",
            "allowed_bots",
            "description",
        }
        unknown = set(raw_agent) - allowed_keys
        if unknown:
            raise ConfigError(
                f"{path}: agent '{name}' has unknown key(s): {', '.join(sorted(unknown))}"
            )

        harness = raw_agent.get("harness")
        if not isinstance(harness, str) or harness not in SUPPORTED_HARNESSES:
            raise ConfigError(
                f"{path}: agent '{name}' has invalid 'harness' {harness!r}; "
                f"expected one of: {', '.join(SUPPORTED_HARNESSES)}"
            )

        workspace_raw = raw_agent.get("workspace")
        if not isinstance(workspace_raw, str) or not workspace_raw.strip():
            raise ConfigError(f"{path}: agent '{name}' requires a non-empty 'workspace'")
        workspace = _expand_path(workspace_raw, Path.cwd())
        if not workspace.is_dir():
            raise ConfigError(
                f"{path}: agent '{name}' workspace does not exist or is not a directory: {workspace}"
            )

        binary_raw = raw_agent.get("binary", harness)
        if not isinstance(binary_raw, str) or not binary_raw.strip():
            raise ConfigError(f"{path}: agent '{name}' has invalid 'binary'")
        binary = binary_raw.strip()
        if check_binaries:
            resolved_binary = shutil.which(binary)
            if resolved_binary is None:
                raise ConfigError(
                    f"{path}: agent '{name}' CLI '{binary}' was not found on PATH. "
                    "Install it or set 'binary' to an absolute path."
                )
            # Pin the absolute path found at startup; subprocesses run with
            # cwd=workspace, so relative wrapper paths must not be re-resolved.
            # abspath (not resolve) keeps symlinks/shims such as versioned CLI
            # links intact across upgrades.
            binary = os.path.abspath(resolved_binary)

        timeout_raw = raw_agent.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)) or timeout_raw <= 0:
            raise ConfigError(
                f"{path}: agent '{name}' timeout_seconds must be a positive number"
            )

        options_raw = raw_agent.get("options", {})
        if not isinstance(options_raw, dict):
            raise ConfigError(f"{path}: agent '{name}' options must be an object")
        _validate_options(name, harness, options_raw)

        env_raw = raw_agent.get("env", {})
        if not isinstance(env_raw, dict) or any(
            not isinstance(k, str) or not isinstance(v, (str, int, float))
            for k, v in env_raw.items()
        ):
            raise ConfigError(
                f"{path}: agent '{name}' env must be an object of string/number values"
            )
        env = {str(k): str(v) for k, v in env_raw.items()}

        channels_raw = raw_agent.get("channels", [])
        if not isinstance(channels_raw, list) or any(
            not isinstance(ch, str) or not ch.strip() for ch in channels_raw
        ):
            raise ConfigError(f"{path}: agent '{name}' channels must be a list of channel IDs")
        channels: list[str] = []
        for channel in channels_raw:
            channel_id = channel.strip()
            owner = channel_routes.get(channel_id)
            if owner is not None and owner != name:
                raise ConfigError(
                    f"{path}: channel {channel_id} is assigned to both '{owner}' and '{name}'"
                )
            channel_routes[channel_id] = name
            channels.append(channel_id)

        allowed_bots: tuple[str, ...] | None = None
        if "allowed_bots" in raw_agent:
            allowed_bots_raw = raw_agent["allowed_bots"]
            if not isinstance(allowed_bots_raw, list) or any(
                not isinstance(item, str) or not item.strip()
                for item in allowed_bots_raw
            ):
                raise ConfigError(
                    f"{path}: agent '{name}' allowed_bots must be a list of Slack bot user IDs"
                )
            normalized_bots: list[str] = []
            for raw_bot_id in allowed_bots_raw:
                bot_item = raw_bot_id.strip()
                mention = _USER_ID_TOKEN_RE.fullmatch(bot_item)
                if mention:
                    bot_item = mention.group(1)
                if bot_item not in normalized_bots:
                    normalized_bots.append(bot_item)
            allowed_bots = tuple(normalized_bots)

        description_raw = raw_agent.get("description", "")
        if not isinstance(description_raw, str):
            raise ConfigError(f"{path}: agent '{name}' description must be a string")

        agents[name] = AgentConfig(
            name=name,
            harness=harness,
            workspace=workspace,
            binary=binary,
            timeout_seconds=float(timeout_raw),
            options=dict(options_raw),
            env=env,
            channels=tuple(channels),
            allowed_bots=allowed_bots,
            description=description_raw.strip(),
        )

    default_agent = raw.get("default_agent")
    if default_agent is None:
        if len(agents) != 1:
            raise ConfigError(
                f"{path}: set 'default_agent' when more than one agent is configured"
            )
        default_agent = next(iter(agents))
    if not isinstance(default_agent, str) or default_agent not in agents:
        raise ConfigError(
            f"{path}: default_agent {default_agent!r} does not match a configured agent"
        )

    return BridgeConfig(
        default_agent=default_agent,
        agents=agents,
        channel_routes=dict(channel_routes),
    )


def _validate_options(agent_name: str, harness: str, options: Mapping[str, Any]) -> None:
    allowed = dict(_OPTION_TYPES[harness])
    allowed["extra_args"] = "str_list"

    for key, value in options.items():
        expected = allowed.get(key)
        if expected is None:
            raise ConfigError(
                f"agent '{agent_name}': option '{key}' is not supported for harness '{harness}'. "
                f"Allowed options: {', '.join(sorted(allowed))}"
            )
        if expected == "bool":
            if not isinstance(value, bool):
                raise ConfigError(f"agent '{agent_name}': option '{key}' must be true or false")
        elif expected == "int":
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ConfigError(f"agent '{agent_name}': option '{key}' must be a positive integer")
        elif expected == "str":
            if not isinstance(value, str) or not value.strip():
                raise ConfigError(f"agent '{agent_name}': option '{key}' must be a non-empty string")
        elif expected == "str_list":
            valid_list = isinstance(value, list) and all(
                isinstance(item, str) and bool(item) for item in value
            )
            if not valid_list:
                raise ConfigError(
                    f"agent '{agent_name}': option '{key}' must be a list of non-empty strings"
                )

        choices = _ENUM_OPTIONS[harness].get(key)
        if choices is not None and value not in choices:
            raise ConfigError(
                f"agent '{agent_name}': option '{key}' must be one of: {', '.join(sorted(choices))}"
            )


# ---------------------------------------------------------------------------
# Persistent SQLite state
# ---------------------------------------------------------------------------


class StateStore:
    """Small SQLite store: thread bindings, sessions, and message de-duplication."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS threads (
                    team_id     TEXT NOT NULL,
                    channel_id  TEXT NOT NULL,
                    thread_ts   TEXT NOT NULL,
                    agent_name  TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL,
                    PRIMARY KEY (team_id, channel_id, thread_ts)
                );

                CREATE TABLE IF NOT EXISTS sessions (
                    team_id     TEXT NOT NULL,
                    channel_id  TEXT NOT NULL,
                    thread_ts   TEXT NOT NULL,
                    agent_name  TEXT NOT NULL,
                    harness     TEXT NOT NULL,
                    session_id  TEXT NOT NULL,
                    workspace   TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL,
                    PRIMARY KEY (team_id, channel_id, thread_ts, agent_name)
                );

                CREATE TABLE IF NOT EXISTS processed_messages (
                    team_id     TEXT NOT NULL,
                    channel_id  TEXT NOT NULL,
                    message_ts  TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    PRIMARY KEY (team_id, channel_id, message_ts)
                );

                CREATE TABLE IF NOT EXISTS bot_turns (
                    team_id     TEXT NOT NULL,
                    channel_id  TEXT NOT NULL,
                    thread_ts   TEXT NOT NULL,
                    turn_count  INTEGER NOT NULL,
                    updated_at  TEXT NOT NULL,
                    PRIMARY KEY (team_id, channel_id, thread_ts)
                );

                CREATE INDEX IF NOT EXISTS idx_sessions_thread
                    ON sessions (team_id, channel_id, thread_ts);
                """
            )

    def claim_message(self, team_id: str, channel_id: str, message_ts: str) -> bool:
        """Atomically mark a Slack message as handled. False means duplicate."""
        with self._connection() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO processed_messages
                    (team_id, channel_id, message_ts, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (team_id, channel_id, message_ts, _utc_now()),
            )
            return cur.rowcount == 1

    def increment_bot_turns(
        self, team_id: str, channel_id: str, thread_ts: str
    ) -> int:
        """Atomically increment and return consecutive bot turns for a thread."""
        now = _utc_now()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO bot_turns (team_id, channel_id, thread_ts, turn_count, updated_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT (team_id, channel_id, thread_ts)
                DO UPDATE SET turn_count = turn_count + 1,
                              updated_at = excluded.updated_at
                """,
                (team_id, channel_id, thread_ts, now),
            )
            row = conn.execute(
                """
                SELECT turn_count FROM bot_turns
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ?
                """,
                (team_id, channel_id, thread_ts),
            ).fetchone()
            return int(row["turn_count"])

    def get_bot_turns(self, team_id: str, channel_id: str, thread_ts: str) -> int:
        """Return consecutive bot turns recorded for a thread."""
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT turn_count FROM bot_turns
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ?
                """,
                (team_id, channel_id, thread_ts),
            ).fetchone()
            return int(row["turn_count"]) if row else 0

    def reset_bot_turns(self, team_id: str, channel_id: str, thread_ts: str) -> None:
        """Reset consecutive bot turn count after a human posts in the thread."""
        with self._connection() as conn:
            conn.execute(
                """
                DELETE FROM bot_turns
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ?
                """,
                (team_id, channel_id, thread_ts),
            )

    def get_thread_agent(self, team_id: str, channel_id: str, thread_ts: str) -> str | None:
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT agent_name FROM threads
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ?
                """,
                (team_id, channel_id, thread_ts),
            ).fetchone()
            return str(row["agent_name"]) if row else None

    def bind_thread(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        agent_name: str,
        *,
        overwrite: bool = False,
    ) -> str:
        """Bind a thread to an agent and return the effective agent name.

        With overwrite=False this is race-safe: if another handler inserted a
        binding first, the existing binding wins.
        """
        now = _utc_now()
        with self._connection() as conn:
            if overwrite:
                conn.execute(
                    """
                    INSERT INTO threads
                        (team_id, channel_id, thread_ts, agent_name, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT (team_id, channel_id, thread_ts)
                    DO UPDATE SET agent_name = excluded.agent_name,
                                  updated_at = excluded.updated_at
                    """,
                    (team_id, channel_id, thread_ts, agent_name, now, now),
                )
                return agent_name

            conn.execute(
                """
                INSERT OR IGNORE INTO threads
                    (team_id, channel_id, thread_ts, agent_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (team_id, channel_id, thread_ts, agent_name, now, now),
            )
            row = conn.execute(
                """
                SELECT agent_name FROM threads
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ?
                """,
                (team_id, channel_id, thread_ts),
            ).fetchone()
            return str(row["agent_name"])

    def get_session(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        agent_name: str,
        *,
        harness: str | None = None,
        workspace: Path | None = None,
    ) -> str | None:
        """Return the stored session id, optionally only if harness/workspace match.

        Most callers pass harness and workspace so that changing an agent's
        harness or workspace in agents.json starts a fresh session instead of
        handing an incompatible id to a different CLI or directory.
        """
        with self._connection() as conn:
            row = conn.execute(
                """
                SELECT session_id, harness, workspace FROM sessions
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ? AND agent_name = ?
                """,
                (team_id, channel_id, thread_ts, agent_name),
            ).fetchone()
            if row is None:
                return None
            if harness is not None and row["harness"] != harness:
                return None
            if workspace is not None and row["workspace"] != str(workspace):
                return None
            return str(row["session_id"])

    def delete_session(
        self, team_id: str, channel_id: str, thread_ts: str, agent_name: str
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                DELETE FROM sessions
                WHERE team_id = ? AND channel_id = ? AND thread_ts = ? AND agent_name = ?
                """,
                (team_id, channel_id, thread_ts, agent_name),
            )

    def save_session(
        self,
        team_id: str,
        channel_id: str,
        thread_ts: str,
        agent_name: str,
        harness: str,
        session_id: str,
        workspace: Path,
    ) -> None:
        now = _utc_now()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO sessions
                    (team_id, channel_id, thread_ts, agent_name, harness,
                     session_id, workspace, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (team_id, channel_id, thread_ts, agent_name)
                DO UPDATE SET harness = excluded.harness,
                              session_id = excluded.session_id,
                              workspace = excluded.workspace,
                              updated_at = excluded.updated_at
                """,
                (
                    team_id,
                    channel_id,
                    thread_ts,
                    agent_name,
                    harness,
                    session_id,
                    str(workspace),
                    now,
                    now,
                ),
            )


# ---------------------------------------------------------------------------
# Slack text helpers
# ---------------------------------------------------------------------------


def strip_bot_mention(text: str, bot_user_id: str) -> str:
    """Remove the bot's own <@BOT_ID> mention(s) and unescape Slack entities.

    Only the mention and one separator whitespace character are removed;
    indentation inside the prompt (pasted Python, YAML, diffs, ...) is kept.
    """
    if bot_user_id:
        pattern = re.compile(
            r"<@" + re.escape(bot_user_id) + r"(?:\|[^>]*)?>(?:[ \t]|\r?\n)?"
        )
        text = pattern.sub("", text)

    # Slack wraps URLs as <https://example.com> or <https://example.com|label>.
    # Unwrap them before HTML-unescaping, while literal user-typed '<' is still
    # encoded as &lt; and therefore cannot be mistaken for Slack link markup.
    text = _SLACK_LINK_RE.sub(_unwrap_slack_link, text)
    # Slack escapes user-typed &, <, > as HTML entities in event text.
    text = html.unescape(text)
    return text.lstrip("\r\n").rstrip()


def _unwrap_slack_link(match: re.Match[str]) -> str:
    """Turn Slack link markup into text while keeping non-trivial URLs.

    <url> -> url; <url|url> (or a domain label matching the URL) -> label;
    <url|some words> -> "some words (url)" so the agent still gets the target.
    """
    url = match.group(1)
    label = match.group(2)
    if label is None:
        return url
    label = label.strip()
    if not label:
        return url
    if url.startswith(("http://", "https://")):
        bare = url.split("://", 1)[1]
    elif url.startswith("mailto:"):
        bare = url[len("mailto:") :]
    else:
        bare = url
    if label == url or label.rstrip("/") == bare.rstrip("/"):
        return label
    return f"{label} ({url})"


def parse_agent_directive(
    text: str, agents: Mapping[str, AgentConfig]
) -> tuple[str | None, str, str | None]:
    """Parse a leading 'agent:<name> <prompt>' directive.

    Returns (agent_name, remaining_prompt, error_message).
    """
    match = _DIRECTIVE_RE.match(text)
    if not match:
        return None, text, None
    requested = match.group(1).lower()
    # The regex consumes same-line spaces or one newline separator; leading
    # indentation on the next line is preserved for pasted code.
    rest = text[match.end() :].lstrip("\r\n")
    if requested not in agents:
        available = ", ".join(f"`{name}`" for name in agents)
        return None, rest, f"Unknown agent `{requested}`. Available agents: {available}."
    return requested, rest, None


def extract_prompt_and_directive(
    raw_text: str, bot_user_id: str, agents: Mapping[str, AgentConfig]
) -> tuple[str | None, str, str | None]:
    """Strip the bot mention and parse an 'agent:<name>' directive.

    Accepts 'agent:<name>' either immediately after the bot's '<@BOT_ID>'
    mention (even when prose precedes the mention) or at the start of the
    stripped message (for DMs or 'agent:<name> <@BOT_ID> ...').
    """
    if bot_user_id:
        pattern = re.compile(
            r"<@"
            + re.escape(bot_user_id)
            + r"(?:\|[^>]*)?>(?:[ \t]*|\r?\n)agent:([A-Za-z0-9_-]+)(?:[ \t]+|\r?\n|$)"
        )
        match = pattern.search(raw_text)
        if match:
            requested = match.group(1).lower()
            before = raw_text[: match.start()]
            after = raw_text[match.end() :]
            sep = (
                "\n"
                if (
                    before
                    and not before.endswith(("\n", "\r"))
                    and match.group(0).endswith(("\n", "\r"))
                )
                else ""
            )
            prompt = strip_bot_mention(before + sep + after, bot_user_id)
            if requested not in agents:
                available = ", ".join(f"`{name}`" for name in agents)
                return (
                    None,
                    prompt,
                    f"Unknown agent `{requested}`. Available agents: {available}.",
                )
            return requested, prompt, None

    prompt = strip_bot_mention(raw_text, bot_user_id)
    return parse_agent_directive(prompt, agents)


def escape_slack_text(
    text: str, *, allow_mentions: Sequence[str] | frozenset[str] | set[str] = ()
) -> str:
    """Escape agent output so Slack renders it literally instead of as markup.

    Slack interprets &, < and > (mentions, links, broadcasts) in message text;
    escaping them prevents output from pinging users or disguising links while
    Slack still displays the original characters.  User IDs in allow_mentions
    (used for explicitly allowed peer bots in channels) are restored as
    canonical <@USER_ID> mentions.
    """
    escaped = html.escape(text, quote=False)
    if not allow_mentions:
        return escaped
    allowed = set(allow_mentions)

    def _restore(match: re.Match[str]) -> str:
        user_id = match.group(1)
        if user_id in allowed:
            return f"<@{user_id}>"
        return match.group(0)

    return _ESCAPED_USER_MENTION_RE.sub(_restore, escaped)


def _fence_close(marker: str) -> str:
    run_match = re.match(r"^(`+|~+)", marker)
    run = run_match.group(1) if run_match else "```"
    return run[0] * len(run)


def _fence_transition(line: str, current: str | None) -> str | None:
    """Return the open-fence marker after processing one line."""
    match = _FENCE_OPEN_RE.match(line)
    if current is None:
        if not match:
            return None
        run, info = match.group(1), match.group(2)
        # CommonMark: a backtick fence's info string cannot contain backticks.
        # This keeps one-line spans like ```npm test``` from opening a fence.
        if run[0] == "`" and "`" in info:
            return None
        # Reopen continuations with a short canonical marker (fence + first
        # word of the info string) so huge info strings cannot bloat chunks.
        words = info.strip().split()
        language = words[0][:32] if words else ""
        return run + language

    if match:
        run = match.group(1)
        current_close = _fence_close(current)
        if (
            run[0] == current[0]
            and len(run) >= len(current_close)
            and match.group(2).strip() == ""
        ):
            return None
    return current


def _render_chunk(lines: Sequence[str], prefix_fence: str | None, end_fence: str | None) -> str:
    prefix = f"{prefix_fence}\n" if prefix_fence else ""
    body = "\n".join(lines)
    suffix = f"\n{_fence_close(end_fence)}" if end_fence else ""
    return prefix + body + suffix


def _avoid_entity_split(line: str, cut: int) -> int:
    """Move a hard cut so an escaped entity like &lt; or &amp; is not split."""
    for match in _SLACK_ENTITY_RE.finditer(line):
        if match.start() >= cut:
            break
        if match.start() < cut < match.end():
            return match.start() if match.start() > 0 else match.end()
    return cut


def _split_long_line(line: str, max_len: int) -> tuple[str, str]:
    """Split a line into (piece, rest), preferring whitespace boundaries."""
    if max_len <= 0:
        max_len = 1
    if len(line) <= max_len:
        return line, ""
    cut = max_len
    window = line[: max_len + 1]
    # Prefer the last whitespace within the limit (but avoid tiny pieces).
    for idx in range(len(window) - 1, max(max_len // 2, 0), -1):
        if window[idx].isspace():
            cut = idx
            break
    cut = _avoid_entity_split(line, cut)
    piece = line[:cut].rstrip()
    if not piece:
        piece = line[:max_len]
        cut = max_len
    rest = line[cut:]
    if rest[:1].isspace():
        rest = rest[1:]
    return piece, rest


def chunk_message(text: str, limit: int = DEFAULT_CHUNK_CHARS) -> list[str]:
    """Split text into Slack-safe chunks (<= limit chars).

    Breaks prefer line boundaries, then word boundaries, and fenced code blocks
    are closed at the end of a chunk and reopened (with their language tag) at
    the start of the next chunk.
    """
    if not text:
        return []
    limit = max(50, int(limit))
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    chunks: list[str] = []
    chunk_lines: list[str] = []
    # If a chunk starts in the middle of a fenced block, prefix_fence is the
    # opening marker to re-emit; fence_state is the fence open after the last
    # line currently buffered (and therefore the fence to close when flushed).
    prefix_fence: str | None = None
    fence_state: str | None = None

    def flush() -> None:
        nonlocal chunk_lines, prefix_fence
        if chunk_lines:
            chunks.append(_render_chunk(chunk_lines, prefix_fence, fence_state))
            chunk_lines = []
            prefix_fence = fence_state

    for line in lines:
        state_after = _fence_transition(line, fence_state)

        # Fast path: the line fits in the chunk being built.
        if len(_render_chunk(chunk_lines + [line], prefix_fence, state_after)) <= limit:
            chunk_lines.append(line)
            fence_state = state_after
            continue

        # Finish the current chunk and retry the line in a fresh chunk.
        if chunk_lines:
            flush()
            if len(_render_chunk([line], prefix_fence, state_after)) <= limit:
                chunk_lines.append(line)
                fence_state = state_after
                continue

        # The line alone is too long even in an empty chunk: split it. Any
        # non-final piece keeps the fence state from before this line; the
        # final piece applies the line's real fence transition.
        remaining = line
        while remaining:
            if len(_render_chunk([remaining], prefix_fence, state_after)) <= limit:
                chunk_lines.append(remaining)
                fence_state = state_after
                remaining = ""
                break

            prefix_len = len(prefix_fence) + 1 if prefix_fence else 0
            suffix_len = len(_fence_close(fence_state)) + 1 if fence_state else 0
            max_len = max(1, limit - prefix_len - suffix_len)
            piece, rest = _split_long_line(remaining, max_len)
            if not rest:
                # Defensive fallback; normally the check above accepts it.
                chunk_lines.append(piece)
                fence_state = state_after
                remaining = ""
                break

            chunks.append(_render_chunk([piece], prefix_fence, fence_state))
            prefix_fence = fence_state
            remaining = rest

    if chunk_lines:
        chunks.append(_render_chunk(chunk_lines, prefix_fence, fence_state))
    # Blank buffers (e.g. the blank line after a paragraph that exactly filled
    # the previous chunk) would make Slack reject the post with no_text.
    return [chunk for chunk in chunks if chunk.strip()]


def format_help_text(config: BridgeConfig, routed_agent: str) -> str:
    lines = [
        ":wave: *Slack Agent Bridge*",
        "",
        (
            f"This conversation is routed to `{routed_agent}`. Send a prompt, or pick "
            "another agent with `agent:<name> <prompt>`."
        ),
        "",
        "*Available agents:*",
    ]
    for name, agent in config.agents.items():
        tags = [agent.harness]
        if name == config.default_agent:
            tags.append("default")
        description = f" — {agent.description}" if agent.description else ""
        lines.append(f"• `{name}` ({', '.join(tags)}){description}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI execution helpers
# ---------------------------------------------------------------------------


def _child_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the subprocess environment without leaking Slack secrets."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("SLACK_")
        and key
        not in {
            "ALLOWED_SLACK_USER_IDS",
            "ALLOWED_BOT_USER_IDS",
            "MENTIONABLE_USER_IDS",
        }
    }
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def _extract_error_text(value: Any) -> str | None:
    """Pull a human-readable error message out of nested JSON error shapes."""
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, Mapping):
        for key in ("message", "error", "detail", "reason"):
            if key in value:
                found = _extract_error_text(value[key])
                if found:
                    return found
        data = value.get("data")
        if data is not None:
            return _extract_error_text(data)
        item = value.get("item")
        if isinstance(item, Mapping) and item.get("type") == "error":
            severity = str(item.get("severity", "")).lower()
            if severity not in {"warning", "info"}:
                return _extract_error_text(item.get("message"))
    return None


def _structured_stdout_errors(stdout: str) -> list[str]:
    """Extract error messages from JSON/JSONL events printed to stdout."""
    messages: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, Mapping):
            continue
        if event.get("is_error"):
            # Claude's error document is {"type":"result","is_error":true,
            # "result":"real message",...}; avoid reporting the usage JSON.
            found = _extract_error_text(event.get("result")) or _extract_error_text(
                event.get("error")
            )
            if found:
                messages.append(found)
            continue
        if event.get("type") in {"error", "turn.failed", "thread.failed"}:
            found = _extract_error_text(event)
            if found:
                messages.append(found)
        elif isinstance(event.get("item"), Mapping):
            item = event["item"]
            if item.get("type") == "error":
                severity = str(item.get("severity", "")).lower()
                if severity not in {"warning", "info"}:
                    found = _extract_error_text(item.get("message"))
                    if found:
                        messages.append(found)
        elif isinstance(event.get("error"), Mapping):
            found = _extract_error_text(event.get("error"))
            if found:
                messages.append(found)
    return messages


def _process_failure_detail(stdout: str, stderr: str) -> str:
    messages: list[str] = []
    if stderr.strip():
        messages.append(stderr.strip())
    messages.extend(_structured_stdout_errors(stdout))
    if not messages and stdout.strip():
        # Plain-text output fallback (do not use this for session-missing
        # detection: arbitrary stdout text may merely mention an error phrase).
        messages.append(stdout.strip())
    return _short_error(" ".join(messages), 1000)


def _partial_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _read_temp_text(handle: Any) -> str:
    try:
        handle.flush()
        handle.seek(0)
        return _partial_text(handle.read())
    except (OSError, ValueError):
        return ""


def _run_cli(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: float,
    input_text: str | None,
    env: Mapping[str, str] | None,
    display_name: str,
) -> tuple[str, str]:
    """Run an agent CLI without a shell, capture output, and enforce a timeout.

    Stdin/stdout/stderr use unlinked temporary files rather than pipes. A
    descendant in a separate session that inherits the output descriptors can
    therefore never keep a worker (or shutdown) blocked waiting for EOF.
    """
    command = [str(part) for part in argv]
    cancel_event = getattr(_RUN_CONTEXT, "cancel_event", None)
    stdin_handle: Any = None
    stdout_handle: Any = None
    stderr_handle: Any = None

    try:
        if input_text is not None:
            stdin_handle = tempfile.TemporaryFile()
            stdin_handle.write(input_text.encode("utf-8"))
            stdin_handle.seek(0)
            stdin_arg: Any = stdin_handle
        else:
            stdin_arg = subprocess.DEVNULL
        stdout_handle = tempfile.TemporaryFile()
        stderr_handle = tempfile.TemporaryFile()

        try:
            proc = subprocess.Popen(
                command,
                cwd=str(cwd),
                stdin=stdin_arg,
                stdout=stdout_handle,
                stderr=stderr_handle,
                env=_child_env(env),
                start_new_session=(os.name == "posix"),
            )
        except FileNotFoundError as exc:
            raise HarnessError(f"CLI not found: {display_name}") from exc
        except OSError as exc:
            raise HarnessError(f"Could not start {display_name}: {exc}") from exc

        # Register under the same lock close() uses to snapshot active
        # processes. If shutdown won the race, kill the just-started child.
        abort_for_shutdown = False
        registered = False
        with _ACTIVE_PROCESSES_LOCK:
            if cancel_event is not None and cancel_event.is_set():
                abort_for_shutdown = True
                _signal_process_group(proc, signal.SIGKILL)
            else:
                _ACTIVE_PROCESSES.add(proc)
                registered = True

        try:
            if abort_for_shutdown:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    _signal_process_group(proc, signal.SIGKILL)
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
                raise HarnessError(
                    "Bridge is shutting down",
                    stdout=_read_temp_text(stdout_handle),
                    stderr=_read_temp_text(stderr_handle),
                )

            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                # Give the CLI a short chance to clean up; always SIGKILL the
                # group afterwards because children in it may have ignored
                # SIGTERM even if the group leader exited.
                _signal_process_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                _signal_process_group(proc, signal.SIGKILL)
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                raise HarnessError(
                    f"{display_name} timed out after {timeout:g}s",
                    stdout=_read_temp_text(stdout_handle),
                    stderr=_read_temp_text(stderr_handle),
                ) from None

            stdout = _read_temp_text(stdout_handle)
            stderr = _read_temp_text(stderr_handle)
            if proc.returncode != 0:
                detail = _process_failure_detail(stdout, stderr)
                message = f"{display_name} exited with code {proc.returncode}"
                if detail:
                    message += f": {detail}"
                # Detect a dead session only from structured errors or stderr,
                # not arbitrary stdout that might merely quote the phrase.
                session_source = "\n".join(
                    part
                    for part in (
                        stderr.strip(),
                        "\n".join(_structured_stdout_errors(stdout)),
                    )
                    if part
                )
                if _is_session_missing_text(session_source):
                    raise SessionNotFoundError(message, stdout=stdout, stderr=stderr)
                raise HarnessError(message, stdout=stdout, stderr=stderr)
            return stdout, stderr
        finally:
            if registered:
                with _ACTIVE_PROCESSES_LOCK:
                    _ACTIVE_PROCESSES.discard(proc)
    finally:
        for handle in (stdin_handle, stdout_handle, stderr_handle):
            try:
                if handle is not None:
                    handle.close()
            except OSError:
                pass


def _parse_json_document(stdout: str, display_name: str) -> Any:
    raw = stdout.strip()
    if not raw:
        raise HarnessError(f"{display_name} produced no output")
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        # Tolerate a stray log line before the final JSON document.
        for line in reversed(raw.splitlines()):
            stripped = line.strip()
            if not stripped.startswith(("{", "[")):
                continue
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                continue
        raise HarnessError(
            f"Could not parse JSON output from {display_name}: {_short_error(raw, 300)}"
        ) from None


def _iter_json_events(stdout: str, display_name: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            value = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            events.append(value)
    if not events:
        raise HarnessError(
            f"Could not parse JSON events from {display_name}: {_short_error(stdout, 300)}"
        )
    return events


def _extract_codex_thread_id(stdout: str) -> str | None:
    """Best-effort thread id extraction from possibly partial JSONL stdout."""
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(event, dict)
            and event.get("type") == "thread.started"
            and event.get("thread_id")
        ):
            return str(event["thread_id"])
    return None


# ---------------------------------------------------------------------------
# Harness adapters
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AgentReply:
    text: str
    session_id: str


class Harness(Protocol):
    name: str

    def run(
        self, agent: AgentConfig, prompt: str, session_id: str | None
    ) -> AgentReply: ...


def _append_opt(argv: list[str], flag: str, value: Any) -> None:
    if value is not None and value != "":
        argv.extend([flag, str(value)])


def _add_dir_args(agent: AgentConfig) -> list[str]:
    args: list[str] = []
    for directory in agent.option("add_dirs", []) or []:
        args.extend(["--add-dir", str(_expand_path(directory, agent.workspace))])
    return args


class AgyHarness:
    """Antigravity CLI.

    New:     agy --no-server --output-format json --print=<prompt>
    Resume:  agy --no-server --conversation <conversation_id> \
                  --output-format json --print=<prompt>
    The JSON document contains conversation_id, status, and response.
    --no-server runs an embedded language server, so the subprocess owns the
    turn, inherits per-agent env, and is fully killed on timeout.
    """

    name = "agy"

    def run(self, agent: AgentConfig, prompt: str, session_id: str | None) -> AgentReply:
        argv = [agent.binary, "--no-server", "--output-format", "json"]
        if session_id:
            argv.extend(["--conversation", session_id])
        _append_opt(argv, "--model", agent.option("model"))
        _append_opt(argv, "--mode", agent.option("mode"))
        _append_opt(argv, "--effort", agent.option("effort"))
        _append_opt(argv, "--agent", agent.option("agent"))
        if agent.option("dangerously_skip_permissions", False):
            argv.append("--dangerously-skip-permissions")
        argv.extend(_add_dir_args(agent))
        argv.extend(agent.option("extra_args", []) or [])
        # Attached form keeps prompts that begin with '-' from looking like flags.
        argv.append(f"--print={prompt}")

        try:
            stdout, _ = _run_cli(
                argv,
                cwd=agent.workspace,
                timeout=agent.timeout_seconds,
                input_text=None,
                env=agent.env,
                display_name=agent.binary,
            )
        except HarnessError as exc:
            # A timed-out/failed first turn may still have printed the JSON
            # document with its conversation_id; salvage it for the next turn.
            if exc.session_id is None and exc.stdout:
                try:
                    partial = _parse_json_document(exc.stdout, agent.binary)
                except HarnessError:
                    partial = None
                if isinstance(partial, dict):
                    conv = partial.get("conversation_id") or partial.get("conversationId")
                    if conv:
                        exc.session_id = str(conv)
            raise
        data = _parse_json_document(stdout, agent.binary)
        if not isinstance(data, dict):
            raise HarnessError(f"Unexpected JSON output from {agent.binary}")

        text = data.get("response")
        if text is None:
            text = data.get("result", "")
        conversation_id = data.get("conversation_id") or session_id
        known_session = str(conversation_id) if conversation_id else None
        status = str(data.get("status", "SUCCESS")).upper()
        if status not in {"SUCCESS", "OK", "COMPLETED"}:
            error_detail = _extract_error_text(data)
            detail = error_detail or str(text) or str(data.get("status"))
            message = f"agy reported {data.get('status')}: {_short_error(detail, 700)}"
            if error_detail and _is_session_missing_text(error_detail):
                raise SessionNotFoundError(message, session_id=known_session)
            raise HarnessError(message, session_id=known_session)

        if not conversation_id:
            raise HarnessError("agy did not return a conversation_id")
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        return AgentReply(text=text.strip(), session_id=str(conversation_id))


class ClaudeHarness:
    """Claude Code CLI.

    New:     claude -p --output-format json --session-id <uuid>  (prompt on stdin)
    Resume:  claude -p --output-format json --resume <uuid>      (prompt on stdin)
    We pre-generate the UUID for a new session so it can be stored immediately.
    """

    name = "claude"

    def run(self, agent: AgentConfig, prompt: str, session_id: str | None) -> AgentReply:
        new_session = session_id is None
        active_session = session_id or str(uuid.uuid4())
        argv = [agent.binary, "-p", "--output-format", "json"]
        if new_session:
            argv.extend(["--session-id", active_session])
        else:
            argv.extend(["--resume", active_session])

        _append_opt(argv, "--model", agent.option("model"))
        _append_opt(argv, "--permission-mode", agent.option("permission_mode"))
        _append_opt(argv, "--effort", agent.option("effort"))
        if agent.option("dangerously_skip_permissions", False):
            argv.append("--dangerously-skip-permissions")
        argv.extend(_add_dir_args(agent))
        argv.extend(agent.option("extra_args", []) or [])

        try:
            stdout, _ = _run_cli(
                argv,
                cwd=agent.workspace,
                timeout=agent.timeout_seconds,
                input_text=prompt,
                env=agent.env,
                display_name=agent.binary,
            )
        except HarnessError as exc:
            # A failed/timed-out first turn may still have created the session;
            # remember the candidate. A later "session not found" triggers an
            # automatic reset, so a candidate that was never created is harmless.
            if new_session and exc.session_id is None:
                exc.session_id = active_session
            raise
        data = _parse_json_document(stdout, agent.binary)
        if isinstance(data, list):
            results = [
                item
                for item in data
                if isinstance(item, dict) and item.get("type") == "result"
            ]
            if not results:
                raise HarnessError(f"No result object in {agent.binary} output")
            data = results[-1]
        if not isinstance(data, dict):
            raise HarnessError(f"Unexpected JSON output from {agent.binary}")

        returned_session = str(data.get("session_id") or active_session)

        if data.get("is_error"):
            detail = data.get("result") or data.get("error") or data
            detail_text = detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
            message = f"claude reported an error: {_short_error(detail_text, 800)}"
            if _is_session_missing_text(detail_text):
                raise SessionNotFoundError(message, session_id=returned_session)
            raise HarnessError(message, session_id=returned_session)

        text = data.get("result")
        if text is None:
            text = data.get("text", "")
        if not isinstance(text, str):
            text = json.dumps(text, ensure_ascii=False)
        return AgentReply(text=text.strip(), session_id=returned_session)


class CodexHarness:
    """OpenAI Codex CLI.

    New:     codex exec [OPTIONS] -  (prompt on stdin)
    Resume:  codex exec [OPTIONS] resume <thread_id> -  (prompt on stdin)
    Options such as --model, --sandbox, --profile and --add-dir are exec-level
    flags placed before `resume`, so a follow-up uses the same profile,
    writable directories and sandbox policy as the first turn.
    The first JSONL event (thread.started) carries thread_id; the final answer
    is the agent_message item with phase=final_answer (or the last one).
    """

    name = "codex"

    def run(self, agent: AgentConfig, prompt: str, session_id: str | None) -> AgentReply:
        resume = session_id is not None
        argv = [agent.binary, "exec", "--json", "--skip-git-repo-check"]

        _append_opt(argv, "--model", agent.option("model"))
        bypass = bool(agent.option("dangerously_bypass_approvals_and_sandbox", False))
        if agent.option("sandbox") and not bypass:
            _append_opt(argv, "--sandbox", agent.option("sandbox"))
        _append_opt(argv, "--profile", agent.option("profile"))
        argv.extend(_add_dir_args(agent))
        if bypass:
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        argv.extend(agent.option("extra_args", []) or [])
        if resume and session_id:
            argv.append("resume")
            argv.append(session_id)
        # "-" reads the prompt from stdin, avoiding argv quoting/length issues.
        argv.append("-")

        try:
            stdout, _ = _run_cli(
                argv,
                cwd=agent.workspace,
                timeout=agent.timeout_seconds,
                input_text=prompt,
                env=agent.env,
                display_name=agent.binary,
            )
        except HarnessError as exc:
            # A failed/timed-out first turn can still have emitted
            # thread.started before exiting; salvage the thread id.
            if exc.session_id is None and exc.stdout:
                salvaged = _extract_codex_thread_id(exc.stdout)
                if salvaged:
                    exc.session_id = salvaged
            raise
        events = _iter_json_events(stdout, agent.binary)

        thread_id = session_id
        final_answer: str | None = None
        last_agent_message: str | None = None
        fatal_errors: list[str] = []
        transient_errors: list[str] = []
        item_errors: list[str] = []

        for event in events:
            event_type = str(event.get("type") or "")
            if event_type == "thread.started" and event.get("thread_id"):
                thread_id = str(event["thread_id"])
            elif event_type in {"turn.failed", "thread.failed"}:
                message = _extract_error_text(event)
                if message:
                    fatal_errors.append(message)
            elif event_type == "error":
                # Bare `error` events can be transient stream/reconnect notices;
                # only fail on them if the turn does not produce a final answer.
                message = _extract_error_text(event)
                if message:
                    transient_errors.append(message)
            elif event_type == "item.completed":
                item = event.get("item")
                if not isinstance(item, Mapping):
                    continue
                item_type = item.get("type")
                if item_type == "agent_message" and isinstance(item.get("text"), str):
                    last_agent_message = item["text"]
                    if item.get("phase") == "final_answer":
                        final_answer = item["text"]
                elif item_type == "error":
                    severity = str(item.get("severity", "")).lower()
                    if severity not in {"warning", "info"}:
                        message = _extract_error_text(item.get("message"))
                        if message:
                            item_errors.append(message)

        known_session = str(thread_id) if thread_id else None
        if fatal_errors:
            detail = "; ".join(fatal_errors)
            message = f"codex failed: {_short_error(detail, 800)}"
            if _is_session_missing_text(detail):
                raise SessionNotFoundError(message, session_id=known_session)
            raise HarnessError(message, session_id=known_session)
        if final_answer is None:
            final_answer = last_agent_message
        if final_answer is None:
            details = [*item_errors, *transient_errors]
            detail = "; ".join(details) if details else "no agent message returned"
            message = f"codex failed: {_short_error(detail, 800)}"
            if _is_session_missing_text(detail):
                raise SessionNotFoundError(message, session_id=known_session)
            raise HarnessError(message, session_id=known_session)
        if not thread_id:
            raise HarnessError("codex did not return a thread id")

        return AgentReply(text=final_answer.strip(), session_id=str(thread_id))


class OpenCodeHarness:
    """OpenCode CLI.

    New/resume:
      opencode run --standalone --session <session_id> --format json  (stdin)
    --standalone runs a private server for this turn so per-agent env applies
    and a timeout kills the actual work, not just a client of a shared server.
    OpenCode creates the session when the supplied ID does not exist yet, so we
    generate a stable 'ses_<uuid>' identifier up front and store it.
    """

    name = "opencode"

    def run(self, agent: AgentConfig, prompt: str, session_id: str | None) -> AgentReply:
        new_session = session_id is None
        active_session = session_id or f"ses_{uuid.uuid4().hex}"
        argv = [
            agent.binary,
            "run",
            "--standalone",
            "--session",
            active_session,
            "--format",
            "json",
        ]
        _append_opt(argv, "--model", agent.option("model"))
        _append_opt(argv, "--agent", agent.option("agent"))
        if new_session:
            _append_opt(argv, "--title", agent.option("title"))
        if agent.option("auto", False):
            argv.append("--auto")
        argv.extend(agent.option("extra_args", []) or [])

        try:
            stdout, _ = _run_cli(
                argv,
                cwd=agent.workspace,
                timeout=agent.timeout_seconds,
                input_text=prompt,
                env=agent.env,
                display_name=agent.binary,
            )
        except HarnessError as exc:
            # OpenCode creates the supplied id if it does not exist; carrying
            # the candidate forward keeps context after a failed/timed-out turn.
            if new_session and exc.session_id is None:
                exc.session_id = active_session
            raise
        events = _iter_json_events(stdout, agent.binary)

        returned_session = active_session
        text_parts: list[str] = []
        errors: list[str] = []
        for event in events:
            if event.get("sessionID"):
                returned_session = str(event["sessionID"])
            if event.get("type") == "error":
                message = _extract_error_text(event)
                errors.append(message or "unknown error")
                continue
            part = event.get("part")
            if (
                event.get("type") == "text"
                and isinstance(part, Mapping)
                and part.get("type") == "text"
                and isinstance(part.get("text"), str)
            ):
                text_parts.append(part["text"])

        if errors:
            detail = "; ".join(errors)
            message = f"opencode failed: {_short_error(detail, 800)}"
            if _is_session_missing_text(detail):
                raise SessionNotFoundError(message, session_id=returned_session)
            raise HarnessError(message, session_id=returned_session)
        if not text_parts:
            raise HarnessError("opencode returned no text", session_id=returned_session)

        return AgentReply(
            text="\n\n".join(text_parts).strip(),
            session_id=returned_session,
        )


class HermesHarness:
    """Hermes Agent CLI.

    New/resume (named session):
      hermes chat -Q --continue <session_name> --create-if-missing --query-file -
    The query arrives on stdin ('-' means stdin), stdout is only the final
    response, and --create-if-missing makes first use and follow-ups identical.
    """

    name = "hermes"

    def run(self, agent: AgentConfig, prompt: str, session_id: str | None) -> AgentReply:
        session_name = session_id or f"slack-{uuid.uuid4().hex}"
        argv = [agent.binary, "chat", "-Q"]
        _append_opt(argv, "--model", agent.option("model"))
        _append_opt(argv, "--provider", agent.option("provider"))
        _append_opt(argv, "--reasoning", agent.option("reasoning"))
        _append_opt(argv, "--max-turns", agent.option("max_turns"))
        _append_opt(argv, "--run-budget", agent.option("run_budget"))
        if agent.option("yolo", False):
            argv.append("--yolo")
        argv.extend(agent.option("extra_args", []) or [])
        argv.extend(["--continue", session_name, "--create-if-missing", "--query-file", "-"])

        try:
            stdout, _ = _run_cli(
                argv,
                cwd=agent.workspace,
                timeout=agent.timeout_seconds,
                input_text=prompt,
                env=agent.env,
                display_name=agent.binary,
            )
        except HarnessError as exc:
            # --create-if-missing makes this name valid on the next turn even if
            # this attempt failed before the CLI created it.
            if exc.session_id is None:
                exc.session_id = session_name
            raise
        text = _strip_ansi(stdout).strip()
        if not text:
            raise HarnessError("hermes returned no text", session_id=session_name)
        return AgentReply(text=text, session_id=session_name)


def default_harnesses() -> dict[str, Harness]:
    instances: list[Harness] = [
        AgyHarness(),
        ClaudeHarness(),
        CodexHarness(),
        OpenCodeHarness(),
        HermesHarness(),
    ]
    return {harness.name: harness for harness in instances}


# ---------------------------------------------------------------------------
# Bridge orchestration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IncomingMessage:
    team_id: str
    channel_id: str
    message_ts: str
    thread_ts: str
    user_id: str
    is_dm: bool
    is_channel: bool = True
    from_bot: bool = False
    bot_turn: int | None = None


@dataclass(frozen=True)
class AgentTask:
    message: IncomingMessage
    agent_name: str
    prompt: str


@dataclass
class AckHandle:
    reaction: str | None = None
    placeholder_ts: str | None = None


@dataclass
class _QueuedTurn:
    task: AgentTask
    ack_future: Future[AckHandle]
    result_future: Future[None]


class BridgeService:
    """Coordinates Slack events, routing, state, harness execution, and replies."""

    def __init__(
        self,
        *,
        settings: Settings,
        config: BridgeConfig,
        store: StateStore,
        client: Any,
        bot_user_id: str,
        team_id: str = "",
        harnesses: Mapping[str, Harness] | None = None,
    ) -> None:
        self.settings = settings
        self.config = config
        self.store = store
        self.client = client
        self.bot_user_id = bot_user_id
        self.team_id = team_id
        self.harnesses = dict(harnesses) if harnesses is not None else default_harnesses()
        for agent in config.agents.values():
            if agent.harness not in self.harnesses:
                raise ConfigError(f"No adapter registered for harness '{agent.harness}'")
            if agent.allowed_bots is not None:
                unlisted = sorted(
                    set(agent.allowed_bots) - set(settings.allowed_bot_user_ids)
                )
                if unlisted:
                    LOG.warning(
                        "Agent '%s' lists allowed_bots not present in ALLOWED_BOT_USER_IDS "
                        "(they will be ignored): %s",
                        agent.name,
                        ", ".join(unlisted),
                    )
        self._executor = ThreadPoolExecutor(
            max_workers=settings.max_workers, thread_name_prefix="agent-worker"
        )
        # A separate tiny lane posts the receipt reaction/placeholder so it is
        # immediate even when every agent worker is busy with long turns.
        self._ack_executor = ThreadPoolExecutor(
            max_workers=2, thread_name_prefix="slack-ack"
        )
        # Each Slack thread has a FIFO queue drained by at most one worker. Four
        # quick follow-ups in one thread therefore occupy one worker, not four,
        # and always run in arrival order.
        self._queue_guard = threading.Lock()
        self._queues: dict[tuple[str, str, str], deque[_QueuedTurn]] = {}
        self._active_thread_keys: set[tuple[str, str, str]] = set()
        self._shutdown_event = threading.Event()
        self._closed = False

    def _effective_allowed_bots(self, agent_name: str) -> frozenset[str]:
        """Peer bot user IDs allowed to interact with (and be mentioned by) an agent."""
        if self.settings.max_bot_turns <= 0 or not self.settings.allowed_bot_user_ids:
            return frozenset()
        agent = self.config.agents[agent_name]
        if agent.allowed_bots is None:
            return self.settings.allowed_bot_user_ids
        return self.settings.allowed_bot_user_ids & frozenset(agent.allowed_bots)

    # -- Slack event entry point -------------------------------------------

    def on_event(
        self,
        event: Mapping[str, Any],
        *,
        body: Mapping[str, Any] | None = None,
        is_dm: bool = False,
    ) -> Future[None] | None:
        """Accept a Slack event quickly; agent work is queued on a worker.

        Returns the Future for queued work (handy in tests), or None when the
        event was ignored or answered immediately.
        """
        try:
            channel_id = str(event.get("channel") or "")
            message_ts = str(event.get("ts") or "")
            user_id = str(event.get("user") or "")
            if not channel_id or not message_ts or not user_id:
                return None
            subtype = str(event.get("subtype") or "")
            if user_id == self.bot_user_id:
                return None
            if is_dm and not (
                event.get("channel_type") == "im" or channel_id.startswith("D")
            ):
                return None
            is_channel = (
                not is_dm
                and event.get("channel_type") not in {"im", "mpim"}
                and not channel_id.startswith("D")
            )
            is_bot_event = bool(event.get("bot_id")) or subtype == "bot_message"
            if subtype and subtype not in _HANDLED_MESSAGE_SUBTYPES:
                if not (is_bot_event and subtype == "bot_message"):
                    return None

            if is_bot_event:
                if not is_channel:
                    LOG.warning(
                        "Ignoring bot message from %s in non-channel %s",
                        user_id,
                        channel_id,
                    )
                    return None
                if self.settings.max_bot_turns <= 0:
                    LOG.debug(
                        "Ignoring bot message from %s because MAX_BOT_TURNS=0",
                        user_id,
                    )
                    return None
                if user_id not in self.settings.allowed_bot_user_ids:
                    LOG.warning(
                        "Ignoring message from unauthorized Slack bot %s in channel %s",
                        user_id,
                        channel_id,
                    )
                    return None
            elif user_id not in self.settings.allowed_user_ids:
                LOG.warning(
                    "Ignoring message from unauthorized Slack user %s in channel %s",
                    user_id,
                    channel_id,
                )
                return None

            # For a top-level message the message ts is the thread root; replies
            # are posted with thread_ts=message_ts so follow-ups share the key.
            thread_ts = str(event.get("thread_ts") or message_ts)
            team_id = str(
                (body or {}).get("team_id") or event.get("team") or self.team_id
            )
            has_files = subtype == "file_share" or bool(event.get("files"))

            # Claim before doing any work so Slack retries cannot double-run.
            if not self.store.claim_message(team_id, channel_id, message_ts):
                LOG.debug("Ignoring duplicate Slack message %s/%s", channel_id, message_ts)
                return None

            requested_agent, prompt, directive_error = extract_prompt_and_directive(
                str(event.get("text") or ""), self.bot_user_id, self.config.agents
            )
            if directive_error:
                if is_bot_event:
                    LOG.warning(
                        "Ignoring bot %s invalid directive in %s/%s: %s",
                        user_id,
                        channel_id,
                        thread_ts,
                        directive_error,
                    )
                else:
                    self._safe_post(channel_id, thread_ts, f":warning: {directive_error}")
                return None

            existing_agent = self.store.get_thread_agent(team_id, channel_id, thread_ts)
            if requested_agent is not None:
                candidate_agent = requested_agent
                should_overwrite = True
            elif existing_agent in self.config.agents:
                candidate_agent = existing_agent
                should_overwrite = False
            else:
                candidate_agent = self.config.agent_for_channel(channel_id)
                should_overwrite = existing_agent is not None

            if is_bot_event and user_id not in self._effective_allowed_bots(candidate_agent):
                LOG.warning(
                    "Ignoring message from bot %s for agent %s in channel %s",
                    user_id,
                    candidate_agent,
                    channel_id,
                )
                return None

            if not prompt.strip():
                if is_bot_event:
                    LOG.debug(
                        "Ignoring empty bot mention from %s in %s/%s",
                        user_id,
                        channel_id,
                        thread_ts,
                    )
                    return None
                self.store.bind_thread(
                    team_id,
                    channel_id,
                    thread_ts,
                    candidate_agent,
                    overwrite=should_overwrite,
                )
                if has_files:
                    self._safe_post(
                        channel_id,
                        thread_ts,
                        ":paperclip: I can't read Slack attachments yet. Paste the text "
                        "or place the file in the agent's workspace.",
                    )
                else:
                    self._safe_post(
                        channel_id,
                        thread_ts,
                        format_help_text(self.config, candidate_agent),
                    )
                return None

            chosen_agent = self.store.bind_thread(
                team_id,
                channel_id,
                thread_ts,
                candidate_agent,
                overwrite=should_overwrite,
            )
            if is_bot_event and user_id not in self._effective_allowed_bots(chosen_agent):
                LOG.warning(
                    "Ignoring message from bot %s for bound agent %s in channel %s",
                    user_id,
                    chosen_agent,
                    channel_id,
                )
                return None

            if has_files:
                prompt = prompt.rstrip() + _ATTACHMENT_NOTE

            bot_turn: int | None = None
            if is_bot_event:
                bot_turn = self.store.increment_bot_turns(
                    team_id, channel_id, thread_ts
                )
                if bot_turn > self.settings.max_bot_turns:
                    LOG.info(
                        "Bot turn limit reached (%d) for bot=%s channel=%s thread=%s",
                        self.settings.max_bot_turns,
                        user_id,
                        channel_id,
                        thread_ts,
                    )
                    if bot_turn == self.settings.max_bot_turns + 1:
                        # Post once without any peer mention so the loop stops cleanly.
                        self._safe_post(
                            channel_id,
                            thread_ts,
                            escape_slack_text(
                                f":stop_sign: Bot-to-bot turn limit reached "
                                f"({self.settings.max_bot_turns}) for this thread. "
                                "Reply as a human to continue."
                            ),
                        )
                    return None
                prompt = (
                    f"[Bridge note: this message is from peer bot <@{user_id}> in a "
                    f"Slack channel (bot turn {bot_turn}/{self.settings.max_bot_turns}). "
                    f"To reply to that bot, include <@{user_id}> in your response. "
                    "Omit the mention when the conversation is done.]\n\n"
                    + prompt
                )
            else:
                self.store.reset_bot_turns(team_id, channel_id, thread_ts)

            prompt = _SLACK_FORMAT_NOTE + prompt

            incoming = IncomingMessage(
                team_id=team_id,
                channel_id=channel_id,
                message_ts=message_ts,
                thread_ts=thread_ts,
                user_id=user_id,
                is_dm=is_dm,
                is_channel=is_channel,
                from_bot=is_bot_event,
                bot_turn=bot_turn,
            )
            task = AgentTask(message=incoming, agent_name=chosen_agent, prompt=prompt)
            LOG.info(
                "Queued %s agent=%s channel=%s thread=%s message=%s%s",
                "bot-mention" if is_bot_event else ("DM" if is_dm else "mention"),
                chosen_agent,
                channel_id,
                thread_ts,
                message_ts,
                f" bot_turn={bot_turn}/{self.settings.max_bot_turns}"
                if bot_turn is not None
                else "",
            )
            return self._enqueue_task(task)
        except Exception:  # never let a listener exception break Socket Mode
            LOG.exception("Failed to accept Slack event")
            return None

    def _enqueue_task(self, task: AgentTask) -> Future[None] | None:
        incoming = task.message
        key = (incoming.team_id, incoming.channel_id, incoming.thread_ts)
        with self._queue_guard:
            if self._closed:
                self._safe_post(
                    incoming.channel_id,
                    incoming.thread_ts,
                    self._interrupt_notice(task.agent_name),
                )
                return None

        try:
            ack_future = self._ack_executor.submit(self._acknowledge, incoming)
        except RuntimeError:
            return None
        result_future: Future[None] = Future()
        turn = _QueuedTurn(task, ack_future, result_future)

        with self._queue_guard:
            if self._closed:
                result_future.cancel()
                try:
                    self._ack_executor.submit(self._interrupt_cancelled_turn, turn)
                except RuntimeError:
                    pass
                return None

            queue = self._queues.get(key)
            if queue is None:
                queue = deque()
                self._queues[key] = queue
            queue.append(turn)
            if key not in self._active_thread_keys:
                self._active_thread_keys.add(key)
                try:
                    self._executor.submit(self._drain_thread, key)
                except RuntimeError:
                    # Executor already shutting down; undo the enqueue and
                    # tell the user this already-claimed message was dropped.
                    self._active_thread_keys.discard(key)
                    queue.pop()
                    if not queue:
                        self._queues.pop(key, None)
                    result_future.cancel()
                    try:
                        self._ack_executor.submit(self._interrupt_cancelled_turn, turn)
                    except RuntimeError:
                        pass
                    return None
        return result_future

    def _drain_thread(self, key: tuple[str, str, str]) -> None:
        """Run queued turns for one Slack thread in FIFO order."""
        while True:
            with self._queue_guard:
                queue = self._queues.get(key)
                if not queue:
                    self._active_thread_keys.discard(key)
                    self._queues.pop(key, None)
                    return
                turn = queue.popleft()
            try:
                self._run_task(turn.task, turn.ack_future)
            except Exception:
                LOG.exception("Unexpected drainer failure for thread %s", key)
            finally:
                if not turn.result_future.done():
                    turn.result_future.set_result(None)

    # -- Background worker --------------------------------------------------

    def _run_task(self, task: AgentTask, ack_future: Future[AckHandle]) -> None:
        incoming = task.message
        try:
            ack = ack_future.result()
        except Exception:
            LOG.exception("Acknowledgement task failed for thread %s", incoming.thread_ts)
            ack = AckHandle()
        success = False

        try:
            agent = self.config.agents[task.agent_name]
            harness = self.harnesses[agent.harness]
            session_id = self.store.get_session(
                incoming.team_id,
                incoming.channel_id,
                incoming.thread_ts,
                task.agent_name,
                harness=agent.harness,
                workspace=agent.workspace,
            )
            LOG.info(
                "Running agent=%s harness=%s thread=%s resumed=%s",
                agent.name,
                agent.harness,
                incoming.thread_ts,
                bool(session_id),
            )
            previous_cancel_event = getattr(_RUN_CONTEXT, "cancel_event", None)
            _RUN_CONTEXT.cancel_event = self._shutdown_event
            try:
                reply = self._run_turn_with_reset(agent, harness, task, session_id)
            except Exception as exc:
                # A new session may have been created before the turn failed or
                # timed out. Remember its candidate id so context is not lost;
                # if it never existed, a later resume self-heals via reset.
                candidate = getattr(exc, "session_id", None)
                if candidate and candidate != session_id:
                    try:
                        self.store.save_session(
                            incoming.team_id,
                            incoming.channel_id,
                            incoming.thread_ts,
                            task.agent_name,
                            agent.harness,
                            candidate,
                            agent.workspace,
                        )
                        LOG.info(
                            "Saved session candidate agent=%s thread=%s",
                            agent.name,
                            incoming.thread_ts,
                        )
                    except Exception:
                        LOG.exception("Could not save session candidate")
                LOG.exception(
                    "Agent run failed agent=%s thread=%s", agent.name, incoming.thread_ts
                )
                if self._closed:
                    notice = self._interrupt_notice(agent.name)
                else:
                    notice = escape_slack_text(
                        f":warning: Agent `{agent.name}` failed: "
                        f"{_short_error(str(exc), 700)}"
                    )
                self._safe_post(incoming.channel_id, incoming.thread_ts, notice)
                return
            finally:
                _RUN_CONTEXT.cancel_event = previous_cancel_event

            self.store.save_session(
                incoming.team_id,
                incoming.channel_id,
                incoming.thread_ts,
                task.agent_name,
                agent.harness,
                reply.session_id,
                agent.workspace,
            )
            # Agents may mention humans who are allowed to chat with the bot
            # plus any extra MENTIONABLE_USER_IDS (mention-only users).  Peer
            # bot IDs stay channel-only mention targets even if one is also
            # listed in the human allowlists.
            allow_mentions = (
                self.settings.allowed_user_ids
                | self.settings.mentionable_user_ids
            ) - self.settings.allowed_bot_user_ids
            if incoming.is_channel:
                allow_mentions |= self._effective_allowed_bots(task.agent_name)
            output = escape_slack_text(
                reply.text or "", allow_mentions=allow_mentions
            ).strip()
            if not output:
                output = "_(The agent returned no text.)_"
            chunks = chunk_message(output, self.settings.chunk_chars)
            try:
                for chunk in chunks:
                    self._post(incoming.channel_id, incoming.thread_ts, chunk)
            except Exception as exc:
                LOG.exception(
                    "Slack delivery failed agent=%s thread=%s",
                    agent.name,
                    incoming.thread_ts,
                )
                if self._closed:
                    notice = self._interrupt_notice(agent.name)
                else:
                    notice = escape_slack_text(
                        f":warning: Agent `{agent.name}` replied, but Slack delivery "
                        f"failed: {_short_error(str(exc), 500)}"
                    )
                self._safe_post(incoming.channel_id, incoming.thread_ts, notice)
                return

            success = True
            LOG.info(
                "Replied agent=%s thread=%s chunks=%d chars=%d",
                agent.name,
                incoming.thread_ts,
                len(chunks),
                len(output),
            )
        except Exception:
            LOG.exception("Unexpected worker failure for thread %s", incoming.thread_ts)
        finally:
            # Interrupted turns get the warning state and an explicit notice.
            self._clear_ack(incoming, ack, success)

    def _run_turn_with_reset(
        self,
        agent: AgentConfig,
        harness: Harness,
        task: AgentTask,
        session_id: str | None,
    ) -> AgentReply:
        """Run one turn, resetting once if the stored CLI session disappeared."""
        incoming = task.message
        attempt_session = session_id
        for attempt in range(2):
            if self._shutdown_event.is_set():
                raise HarnessError("Bridge is shutting down")
            try:
                return harness.run(agent, task.prompt, attempt_session)
            except SessionNotFoundError:
                if attempt_session is None or attempt == 1:
                    raise
                LOG.warning(
                    "Stored session for agent=%s thread=%s no longer exists; retrying fresh",
                    agent.name,
                    incoming.thread_ts,
                )
                self.store.delete_session(
                    incoming.team_id,
                    incoming.channel_id,
                    incoming.thread_ts,
                    task.agent_name,
                )
                attempt_session = None
        raise AssertionError("unreachable")

    # -- Acknowledgement helpers -------------------------------------------

    def _interrupt_notice(self, agent_name: str) -> str:
        return escape_slack_text(
            f":warning: Bridge is restarting; agent `{agent_name}` was interrupted. "
            "Please resend your message."
        )

    def _interrupt_cancelled_turn(self, turn: _QueuedTurn) -> None:
        """Tell the user a queued turn was cancelled by shutdown and clear its ack."""
        incoming = turn.task.message
        try:
            ack = turn.ack_future.result(timeout=5)
        except Exception:
            ack = AckHandle()
        self._clear_ack(incoming, ack, False)
        self._safe_post(
            incoming.channel_id,
            incoming.thread_ts,
            self._interrupt_notice(turn.task.agent_name),
        )

    def _acknowledge(self, incoming: IncomingMessage) -> AckHandle:
        """React immediately; fall back to a thinking message if reactions fail."""
        try:
            self.client.reactions_add(
                channel=incoming.channel_id,
                timestamp=incoming.message_ts,
                name=PENDING_REACTION,
            )
            return AckHandle(reaction=PENDING_REACTION)
        except Exception as exc:
            code = _slack_error_code(exc)
            if code == "already_reacted":
                return AckHandle(reaction=PENDING_REACTION)
            LOG.info(
                "Could not add %s reaction (%s); using a thinking placeholder instead",
                PENDING_REACTION,
                code or type(exc).__name__,
            )

        try:
            response = self.client.chat_postMessage(
                channel=incoming.channel_id,
                thread_ts=incoming.thread_ts,
                text=f":{PENDING_REACTION}: Thinking…",
            )
            placeholder_ts = response.get("ts") if isinstance(response, Mapping) else None
            return AckHandle(placeholder_ts=str(placeholder_ts) if placeholder_ts else None)
        except Exception:
            LOG.warning("Could not post thinking placeholder", exc_info=True)
            return AckHandle()

    def _clear_ack(self, incoming: IncomingMessage, ack: AckHandle, success: bool) -> None:
        if ack.reaction:
            try:
                self.client.reactions_remove(
                    channel=incoming.channel_id,
                    timestamp=incoming.message_ts,
                    name=ack.reaction,
                )
            except Exception as exc:
                code = _slack_error_code(exc)
                if code not in {"no_reaction", "not_reacted", "message_not_found"}:
                    LOG.debug("Could not remove reaction %s (%s)", ack.reaction, code or exc)
            if not success:
                # Swap the pending reaction for a persistent warning marker.
                try:
                    self.client.reactions_add(
                        channel=incoming.channel_id,
                        timestamp=incoming.message_ts,
                        name=WARNING_REACTION,
                    )
                except Exception as exc:
                    code = _slack_error_code(exc)
                    if code != "already_reacted":
                        LOG.debug("Could not add warning reaction (%s)", code or exc)

        if ack.placeholder_ts:
            try:
                self.client.chat_delete(
                    channel=incoming.channel_id, ts=ack.placeholder_ts
                )
            except Exception as exc:
                LOG.debug("Could not delete thinking placeholder (%s)", exc)
                try:
                    self.client.chat_update(
                        channel=incoming.channel_id,
                        ts=ack.placeholder_ts,
                        text=":white_check_mark: Done" if success else ":warning: Failed",
                    )
                except Exception:
                    LOG.debug("Could not update thinking placeholder", exc_info=True)

    # -- Slack posting helpers ---------------------------------------------

    def _post(self, channel_id: str, thread_ts: str, text: str) -> Any:
        return self.client.chat_postMessage(
            channel=channel_id,
            thread_ts=thread_ts,
            text=text,
            unfurl_links=False,
            unfurl_media=False,
        )

    def _safe_post(self, channel_id: str, thread_ts: str, text: str) -> None:
        try:
            self._post(channel_id, thread_ts, text)
        except Exception:
            LOG.exception("Failed to post Slack message in %s/%s", channel_id, thread_ts)

    def close(self) -> None:
        """Stop accepting turns, cancel queued work, and terminate agent CLIs."""
        with self._queue_guard:
            if self._closed:
                return
            self._closed = True
            pending: list[_QueuedTurn] = []
            for queue in self._queues.values():
                while queue:
                    pending.append(queue.popleft())

        # Stop workers from launching new CLIs, then clear/notify queued turns.
        self._shutdown_event.set()
        for turn in pending:
            if not turn.result_future.done():
                turn.result_future.cancel()
            try:
                self._ack_executor.submit(self._interrupt_cancelled_turn, turn)
            except RuntimeError:
                pass

        # Cancel drainers that have not started; running drainers hold at most
        # one active turn per thread. SIGTERM/SIGKILL active CLI process groups
        # so those turns finish promptly instead of blocking shutdown.
        self._executor.shutdown(wait=False, cancel_futures=True)
        _terminate_active_processes()
        self._executor.shutdown(wait=True)
        self._ack_executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Slack Bolt wiring and entrypoint
# ---------------------------------------------------------------------------


def _is_dm_event(event: Mapping[str, Any]) -> bool:
    return event.get("channel_type") == "im" or str(event.get("channel") or "").startswith("D")


def register_slack_handlers(app: App, bridge: BridgeService) -> None:
    """Register the two event subscriptions from manifest.json."""

    @app.event("app_mention")
    def _handle_app_mention(event: dict[str, Any], body: dict[str, Any]) -> None:
        bridge.on_event(event, body=body, is_dm=False)

    @app.event("message")
    def _handle_message(event: dict[str, Any], body: dict[str, Any]) -> None:
        # Only message.im is subscribed, but keep the guard explicit.
        if _is_dm_event(event):
            bridge.on_event(event, body=body, is_dm=True)


def configure_logging() -> None:
    level_name = (os.getenv("LOG_LEVEL") or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )
    if level > logging.DEBUG:
        # Keep Bolt/SDK connection chatter out of normal logs.
        logging.getLogger("slack_bolt").setLevel(logging.WARNING)
        logging.getLogger("slack_sdk").setLevel(logging.WARNING)


def main() -> int:
    load_dotenv()
    configure_logging()

    try:
        settings = Settings.from_env()
        config = load_bridge_config(settings.agents_config_path)
    except ConfigError as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    store = StateStore(settings.state_db_path)
    LOG.info(
        "Loaded %d agent(s) from %s; state DB is %s",
        len(config.agents),
        settings.agents_config_path,
        settings.state_db_path,
    )

    try:
        # Retry rate-limited Slack API calls (429 + Retry-After), which matters
        # when a long agent answer is delivered as many thread chunks.
        client = WebClient(token=settings.slack_bot_token)
        client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=5))
        # Slack Bolt verifies the bot token with auth.test during construction.
        app = App(client=client)
        auth = app.client.auth_test()
    except Exception as exc:
        LOG.error(
            "Slack authentication failed; check SLACK_BOT_TOKEN and app installation: %s",
            _short_error(str(exc), 500),
        )
        return 3

    bot_user_id = str(auth.get("user_id") or "")
    team_id = str(auth.get("team_id") or "")
    if not bot_user_id:
        LOG.error("Slack auth.test did not return a user_id")
        return 3

    try:
        bridge = BridgeService(
            settings=settings,
            config=config,
            store=store,
            client=app.client,
            bot_user_id=bot_user_id,
            team_id=team_id,
        )
    except ConfigError as exc:
        LOG.error("Configuration error: %s", exc)
        return 2

    register_slack_handlers(app, bridge)
    handler = SocketModeHandler(app, settings.slack_app_token)
    stop_event = threading.Event()

    def _request_stop(_signum: int, _frame: Any) -> None:
        # Signal handlers only set the flag; shutdown happens in the main loop.
        stop_event.set()

    signals_to_handle: list[int] = [signal.SIGINT, signal.SIGTERM]
    sighup = getattr(signal, "SIGHUP", None)
    if sighup is not None:
        try:
            # Respect nohup (SIGHUP ignored before startup) so it still works.
            if signal.getsignal(sighup) != signal.SIG_IGN:
                signals_to_handle.append(sighup)
        except (ValueError, OSError):
            pass

    previous_handlers: dict[int, Any] = {}
    for sig in signals_to_handle:
        try:
            previous_handlers[sig] = signal.signal(sig, _request_stop)
        except (ValueError, OSError):
            pass

    try:
        handler.connect()
        LOG.info(
            "Slack Agent Bridge is running (bot_user_id=%s, default_agent=%s, "
            "allowed_bots=%d, max_bot_turns=%d). "
            "Press Ctrl-C or send SIGTERM/SIGHUP to stop.",
            bot_user_id,
            config.default_agent,
            len(settings.allowed_bot_user_ids),
            settings.max_bot_turns,
        )
        while not stop_event.wait(timeout=0.5):
            pass
        LOG.info("Shutdown requested; closing Socket Mode connection…")
    except KeyboardInterrupt:
        LOG.info("Shutting down…")
    finally:
        # Keep our signal handlers installed during cleanup so a second
        # Ctrl-C/SIGTERM cannot interrupt agent termination and notifications.
        # Close the bridge first so no new turn can start while the socket is
        # still shutting down; WebClient calls for interruption notices still work.
        bridge.close()
        try:
            handler.close()
        except Exception:
            LOG.exception("Error while closing Socket Mode connection")
        for sig, previous in previous_handlers.items():
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
