"""Unit tests for app.py. Run with: python -m unittest discover -s tests -v"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app


# ---------------------------------------------------------------------------
# Helpers / fakes
# ---------------------------------------------------------------------------


class FakeSlackClient:
    def __init__(self) -> None:
        self.reactions_added: list[dict] = []
        self.reactions_removed: list[dict] = []
        self.messages: list[dict] = []
        self.updates: list[dict] = []
        self.deleted: list[dict] = []
        self.fail_reactions = False
        self._ts = 0

    def reactions_add(self, **kwargs):
        if self.fail_reactions:
            raise FakeSlackApiError("missing_scope")
        self.reactions_added.append(kwargs)
        return {"ok": True}

    def reactions_remove(self, **kwargs):
        self.reactions_removed.append(kwargs)
        return {"ok": True}

    def chat_postMessage(self, **kwargs):
        self._ts += 1
        self.messages.append(kwargs)
        return {"ok": True, "ts": f"999.{self._ts}"}

    def chat_update(self, **kwargs):
        self.updates.append(kwargs)
        return {"ok": True}

    def chat_delete(self, **kwargs):
        self.deleted.append(kwargs)
        return {"ok": True}


class FakeSlackApiError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"ok": False, "error": code}


class FakeHarness:
    def __init__(self, name: str, *, response: str | None = None, error: Exception | None = None):
        self.name = name
        self.calls: list[dict] = []
        self.counter = 0
        self.response = response
        self.error = error

    def run(self, agent, prompt, session_id):
        self.calls.append(
            {"agent": agent.name, "prompt": prompt, "session_id": session_id}
        )
        if self.error is not None:
            raise self.error
        if session_id is None:
            self.counter += 1
            session_id = f"{self.name}-session-{self.counter}"
        text = self.response if self.response is not None else f"echo from {self.name}: {prompt}"
        return app.AgentReply(text=text, session_id=session_id)


def make_settings(tmp: Path, **overrides) -> app.Settings:
    values = dict(
        slack_bot_token="xoxb-test",
        slack_app_token="xapp-test",
        allowed_user_ids=frozenset({"U_ALLOWED"}),
        agents_config_path=tmp / "agents.json",
        state_db_path=tmp / "state.sqlite3",
        max_workers=2,
        chunk_chars=3000,
    )
    values.update(overrides)
    return app.Settings(**values)


def make_agent(
    tmp: Path,
    name: str,
    harness: str,
    *,
    allowed_bots: tuple[str, ...] | None = None,
    **options,
) -> app.AgentConfig:
    workspace = tmp / f"ws-{name}"
    workspace.mkdir(exist_ok=True)
    return app.AgentConfig(
        name=name,
        harness=harness,
        workspace=workspace,
        binary=sys.executable,
        timeout_seconds=30,
        options=options,
        allowed_bots=allowed_bots,
    )


def make_config(tmp: Path, agents: dict[str, app.AgentConfig], default: str | None = None, channel_routes=None) -> app.BridgeConfig:
    if default is None:
        default = next(iter(agents))
    return app.BridgeConfig(
        default_agent=default,
        agents=agents,
        channel_routes=dict(channel_routes or {}),
    )


def make_bridge(
    tmp: Path,
    harnesses: dict[str, FakeHarness] | None = None,
    settings: app.Settings | None = None,
    **config_kwargs,
):
    tmp.mkdir(parents=True, exist_ok=True)
    if harnesses is None:
        harnesses = {
            "agy": FakeHarness("agy"),
            "claude": FakeHarness("claude"),
            "codex": FakeHarness("codex"),
            "opencode": FakeHarness("opencode"),
            "hermes": FakeHarness("hermes"),
        }
    if "agents" not in config_kwargs:
        agents = {name: make_agent(tmp, name, name) for name in harnesses}
        config_kwargs["agents"] = agents
    config = make_config(tmp, **config_kwargs)
    client = FakeSlackClient()
    bridge = app.BridgeService(
        settings=settings or make_settings(tmp),
        config=config,
        store=app.StateStore(tmp / "state.sqlite3"),
        client=client,
        bot_user_id="UBOT",
        team_id="T1",
        harnesses=harnesses,
    )
    return bridge, client, harnesses


def mention_event(text: str, *, ts: str = "100.1", thread_ts: str | None = None, channel: str = "C1", user: str = "U_ALLOWED", **extra):
    event = {
        "type": "app_mention",
        "user": user,
        "channel": channel,
        "ts": ts,
        "text": text,
    }
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    event.update(extra)
    return event


def dm_event(text: str, *, ts: str = "200.1", thread_ts: str | None = None, channel: str = "D1", user: str = "U_ALLOWED", **extra):
    event = {
        "type": "message",
        "channel_type": "im",
        "user": user,
        "channel": channel,
        "ts": ts,
        "text": text,
    }
    if thread_ts is not None:
        event["thread_ts"] = thread_ts
    event.update(extra)
    return event


# ---------------------------------------------------------------------------
# Configuration tests
# ---------------------------------------------------------------------------


class SettingsTests(unittest.TestCase):
    def test_from_env_valid(self):
        settings = app.Settings.from_env(
            {
                "SLACK_BOT_TOKEN": "xoxb-abc",
                "SLACK_APP_TOKEN": "xapp-xyz",
                "ALLOWED_SLACK_USER_IDS": "U1, <@U2>, U3\nU4",
            }
        )
        self.assertEqual(settings.allowed_user_ids, frozenset({"U1", "U2", "U3", "U4"}))
        self.assertEqual(settings.allowed_bot_user_ids, frozenset())
        self.assertEqual(settings.mentionable_user_ids, frozenset())
        self.assertEqual(settings.max_bot_turns, 10)
        self.assertEqual(settings.chunk_chars, 3000)

        bot_settings = app.Settings.from_env(
            {
                "SLACK_BOT_TOKEN": "xoxb-abc",
                "SLACK_APP_TOKEN": "xapp-xyz",
                "ALLOWED_SLACK_USER_IDS": "U1",
                "ALLOWED_BOT_USER_IDS": "U0BOT1, <@U0BOT2|hermes>",
                "MENTIONABLE_USER_IDS": "U0EXTRA, <@U0EXTRA2>",
                "MAX_BOT_TURNS": "5",
            }
        )
        self.assertEqual(
            bot_settings.allowed_bot_user_ids, frozenset({"U0BOT1", "U0BOT2"})
        )
        self.assertEqual(
            bot_settings.mentionable_user_ids, frozenset({"U0EXTRA", "U0EXTRA2"})
        )
        self.assertEqual(bot_settings.max_bot_turns, 5)

        disabled = app.Settings.from_env(
            {
                "SLACK_BOT_TOKEN": "xoxb-abc",
                "SLACK_APP_TOKEN": "xapp-xyz",
                "ALLOWED_SLACK_USER_IDS": "U1",
                "MAX_BOT_TURNS": "0",
            }
        )
        self.assertEqual(disabled.max_bot_turns, 0)

    def test_from_env_fail_closed_and_required_tokens(self):
        with self.assertRaises(app.ConfigError) as ctx:
            app.Settings.from_env({"ALLOWED_SLACK_USER_IDS": ""})
        message = str(ctx.exception)
        self.assertIn("SLACK_BOT_TOKEN", message)
        self.assertIn("SLACK_APP_TOKEN", message)
        self.assertIn("ALLOWED_SLACK_USER_IDS", message)

    def test_from_env_rejects_bad_prefixes_and_limits(self):
        with self.assertRaises(app.ConfigError) as ctx:
            app.Settings.from_env(
                {
                    "SLACK_BOT_TOKEN": "xoxp-nope",
                    "SLACK_APP_TOKEN": "xoxb-nope",
                    "ALLOWED_SLACK_USER_IDS": "U1",
                    "MAX_WORKERS": "0",
                    "MESSAGE_CHUNK_CHARS": "9999",
                    "MAX_BOT_TURNS": "101",
                }
            )
        message = str(ctx.exception)
        self.assertIn("xoxb-", message)
        self.assertIn("xapp-", message)
        self.assertIn("MAX_WORKERS", message)
        self.assertIn("MESSAGE_CHUNK_CHARS", message)
        self.assertIn("MAX_BOT_TURNS", message)

        with self.assertRaisesRegex(app.ConfigError, "MAX_BOT_TURNS"):
            app.Settings.from_env(
                {
                    "SLACK_BOT_TOKEN": "xoxb-abc",
                    "SLACK_APP_TOKEN": "xapp-xyz",
                    "ALLOWED_SLACK_USER_IDS": "U1",
                    "MAX_BOT_TURNS": "-1",
                }
            )


class ConfigFileTests(unittest.TestCase):
    def _write(self, tmp: Path, data: dict) -> Path:
        path = tmp / "agents.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_load_valid_config_all_harnesses(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            ws = tmp / "ws"
            ws.mkdir()
            agents = {}
            for harness in app.SUPPORTED_HARNESSES:
                agents[harness] = {
                    "harness": harness,
                    "workspace": str(ws),
                    "binary": "python3",
                    "description": f"{harness} agent",
                    "channels": ["C_SHARED"] if harness == "claude" else [],
                    "options": {"extra_args": []},
                }
            path = self._write(
                tmp,
                {"default_agent": "agy", "agents": agents},
            )
            config = app.load_bridge_config(path)
            self.assertEqual(config.default_agent, "agy")
            self.assertEqual(set(config.agents), set(app.SUPPORTED_HARNESSES))
            self.assertEqual(config.agent_for_channel("C_SHARED"), "claude")
            self.assertEqual(config.agent_for_channel("C_OTHER"), "agy")
            self.assertEqual(config.agents["agy"].workspace, ws.resolve())

    def test_single_agent_defaults_to_itself(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            path = self._write(
                tmp,
                {
                    "agents": {
                        "solo": {
                            "harness": "agy",
                            "workspace": str(tmp),
                            "binary": "python3",
                        }
                    }
                },
            )
            config = app.load_bridge_config(path)
            self.assertEqual(config.default_agent, "solo")

    def test_rejects_unknown_harness_duplicate_channel_and_typo_option(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            base = {"harness": "agy", "workspace": str(tmp), "binary": "python3"}

            path = self._write(tmp, {"default_agent": "a", "agents": {"a": {**base, "harness": "bogus"}}})
            with self.assertRaisesRegex(app.ConfigError, "invalid 'harness'"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {
                    "default_agent": "a",
                    "agents": {
                        "a": {**base, "channels": ["C1"]},
                        "b": {**base, "channels": ["C1"]},
                    },
                },
            )
            with self.assertRaisesRegex(app.ConfigError, "assigned to both"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {"default_agent": "a", "agents": {"a": {**base, "options": {"modle": "x"}}}},
            )
            with self.assertRaisesRegex(app.ConfigError, "not supported"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {"default_agent": "a", "agents": {"a": {**base, "options": {"mode": "invalid"}}}},
            )
            with self.assertRaisesRegex(app.ConfigError, "must be one of"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {"agents": {"a": base, "b": base}},
            )
            with self.assertRaisesRegex(app.ConfigError, "default_agent"):
                app.load_bridge_config(path)

    def test_missing_workspace_and_binary_are_clear_errors(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            path = self._write(
                tmp,
                {
                    "agents": {
                        "a": {
                            "harness": "agy",
                            "workspace": str(tmp / "missing"),
                            "binary": "python3",
                        }
                    }
                },
            )
            with self.assertRaisesRegex(app.ConfigError, "workspace does not exist"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {
                    "agents": {
                        "a": {
                            "harness": "agy",
                            "workspace": str(tmp),
                            "binary": "definitely-not-a-real-binary-xyz",
                        }
                    }
                },
            )
            with self.assertRaisesRegex(app.ConfigError, "not found on PATH"):
                app.load_bridge_config(path)

    def test_allowed_bots_validation_and_normalization(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            tmp = Path(raw_tmp)
            base = {"harness": "agy", "workspace": str(tmp), "binary": "python3"}
            path = self._write(
                tmp,
                {
                    "default_agent": "a",
                    "agents": {
                        "a": {**base},
                        "b": {**base, "allowed_bots": []},
                        "c": {**base, "allowed_bots": ["U0BOT1", "<@U0BOT2|hermes>", "U0BOT1"]},
                    },
                },
            )
            config = app.load_bridge_config(path)
            self.assertIsNone(config.agents["a"].allowed_bots)
            self.assertEqual(config.agents["b"].allowed_bots, ())
            self.assertEqual(config.agents["c"].allowed_bots, ("U0BOT1", "U0BOT2"))

            path = self._write(
                tmp,
                {"agents": {"a": {**base, "allowed_bots": "U0BOT1"}}},
            )
            with self.assertRaisesRegex(app.ConfigError, "allowed_bots must be a list"):
                app.load_bridge_config(path)

            path = self._write(
                tmp,
                {"agents": {"a": {**base, "allowed_bots": [""]}}},
            )
            with self.assertRaisesRegex(app.ConfigError, "allowed_bots must be a list"):
                app.load_bridge_config(path)


# ---------------------------------------------------------------------------
# State store tests
# ---------------------------------------------------------------------------


class StateStoreTests(unittest.TestCase):
    def test_thread_binding_dedupe_and_sessions(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            store = app.StateStore(Path(raw_tmp) / "nested" / "state.sqlite3")

            self.assertTrue(store.claim_message("T1", "C1", "1.1"))
            self.assertFalse(store.claim_message("T1", "C1", "1.1"))
            self.assertTrue(store.claim_message("T1", "C2", "1.1"))

            self.assertEqual(store.bind_thread("T1", "C1", "1.1", "agy"), "agy")
            # Non-overwrite keeps the existing binding (race-safe).
            self.assertEqual(store.bind_thread("T1", "C1", "1.1", "claude"), "agy")
            self.assertEqual(store.get_thread_agent("T1", "C1", "1.1"), "agy")
            # Explicit directive can switch agent.
            self.assertEqual(
                store.bind_thread("T1", "C1", "1.1", "codex", overwrite=True), "codex"
            )
            self.assertEqual(store.get_thread_agent("T1", "C1", "1.1"), "codex")

            self.assertIsNone(store.get_session("T1", "C1", "1.1", "agy"))
            store.save_session("T1", "C1", "1.1", "agy", "agy", "conv-1", Path("/tmp"))
            store.save_session("T1", "C1", "1.1", "codex", "codex", "thread-1", Path("/tmp"))
            self.assertEqual(store.get_session("T1", "C1", "1.1", "agy"), "conv-1")
            self.assertEqual(store.get_session("T1", "C1", "1.1", "codex"), "thread-1")
            store.save_session("T1", "C1", "1.1", "agy", "agy", "conv-2", Path("/tmp"))
            self.assertEqual(store.get_session("T1", "C1", "1.1", "agy"), "conv-2")
            # A changed harness or workspace invalidates resume for that agent.
            self.assertEqual(
                store.get_session(
                    "T1", "C1", "1.1", "agy", harness="agy", workspace=Path("/tmp")
                ),
                "conv-2",
            )
            self.assertIsNone(
                store.get_session(
                    "T1", "C1", "1.1", "agy", harness="claude", workspace=Path("/tmp")
                )
            )
            self.assertIsNone(
                store.get_session(
                    "T1", "C1", "1.1", "agy", harness="agy", workspace=Path("/other")
                )
            )

    def test_bot_turns_counter_and_reset(self):
        with tempfile.TemporaryDirectory() as raw_tmp:
            store = app.StateStore(Path(raw_tmp) / "state.sqlite3")
            self.assertEqual(store.get_bot_turns("T1", "C1", "1.1"), 0)
            self.assertEqual(store.increment_bot_turns("T1", "C1", "1.1"), 1)
            self.assertEqual(store.increment_bot_turns("T1", "C1", "1.1"), 2)
            self.assertEqual(store.get_bot_turns("T1", "C1", "1.1"), 2)
            # Isolated per thread.
            self.assertEqual(store.get_bot_turns("T1", "C1", "2.2"), 0)
            store.reset_bot_turns("T1", "C1", "1.1")
            self.assertEqual(store.get_bot_turns("T1", "C1", "1.1"), 0)


# ---------------------------------------------------------------------------
# Text helpers and chunking tests
# ---------------------------------------------------------------------------


class TextHelperTests(unittest.TestCase):
    def test_strip_bot_mention_and_unescape(self):
        self.assertEqual(
            app.strip_bot_mention("<@UBOT> hello &amp; <@UBOT|bridge> world", "UBOT"),
            "hello & world",
        )
        # A mention-looking literal that was HTML-escaped stays in the prompt.
        self.assertEqual(
            app.strip_bot_mention("&lt;@UBOT&gt; keep me", "UBOT"),
            "<@UBOT> keep me",
        )
        # Prompt indentation (code, YAML, diffs) must survive untouched.
        code = "<@UBOT> def f():\n    if x:\n        return 1\n"
        self.assertEqual(
            app.strip_bot_mention(code, "UBOT"),
            "def f():\n    if x:\n        return 1",
        )
        self.assertEqual(
            app.strip_bot_mention("<@UBOT>\n    indented first line", "UBOT"),
            "    indented first line",
        )

    def test_strip_bot_mention_unwraps_slack_links(self):
        self.assertEqual(
            app.strip_bot_mention(
                "<@UBOT> curl <https://x.com/api> and <http://name|name>", "UBOT"
            ),
            "curl https://x.com/api and name",
        )
        self.assertEqual(
            app.strip_bot_mention(
                "<@UBOT> review <https://github.com/o/r/pull/5|this PR>", "UBOT"
            ),
            "review this PR (https://github.com/o/r/pull/5)",
        )
        # Literal user-typed angle brackets stay literal.
        self.assertEqual(
            app.strip_bot_mention("<@UBOT> a &lt;b&gt; c", "UBOT"),
            "a <b> c",
        )

    def test_parse_agent_directive(self):
        agents = {
            "a": mock.sentinel.a,
            "claude": mock.sentinel.claude,
        }
        self.assertEqual(app.parse_agent_directive("hello", agents), (None, "hello", None))
        self.assertEqual(
            app.parse_agent_directive("agent:claude  do this", agents),
            ("claude", "do this", None),
        )
        self.assertEqual(
            app.parse_agent_directive("agent:CLAUDE do this", agents),
            ("claude", "do this", None),
        )
        name, rest, error = app.parse_agent_directive("agent:nope hi", agents)
        self.assertIsNone(name)
        self.assertEqual(rest, "hi")
        self.assertIn("Unknown agent", error or "")
        self.assertIn("`claude`", error or "")
        # Directive on its own line keeps indentation of pasted code below it.
        self.assertEqual(
            app.parse_agent_directive("agent:claude\n    def f():\n        pass", agents),
            ("claude", "    def f():\n        pass", None),
        )

    def test_extract_prompt_and_directive_after_mid_message_mention(self):
        agents = {
            "agy": mock.sentinel.agy,
            "claude": mock.sentinel.claude,
        }
        # Exact Hermes shape: prose before <@UBOT> agent:agy.
        self.assertEqual(
            app.extract_prompt_and_directive(
                "Done — removed reminder. <@UBOT> agent:agy — run checks now",
                "UBOT",
                agents,
            ),
            ("agy", "Done — removed reminder. — run checks now", None),
        )
        # Normal leading mention still works identically, including indentation.
        self.assertEqual(
            app.extract_prompt_and_directive(
                "<@UBOT> agent:claude\n    def f():\n        pass",
                "UBOT",
                agents,
            ),
            ("claude", "    def f():\n        pass", None),
        )
        # Newline after mid-message directive preserves line break.
        self.assertEqual(
            app.extract_prompt_and_directive(
                "Done.\n<@UBOT> agent:agy\n    indented",
                "UBOT",
                agents,
            ),
            ("agy", "Done.\n    indented", None),
        )
        # Unknown directive right after mention reports an error.
        name, prompt, error = app.extract_prompt_and_directive(
            "Done. <@UBOT> agent:nope hi", "UBOT", agents
        )
        self.assertIsNone(name)
        self.assertEqual(prompt, "Done. hi")
        self.assertIn("Unknown agent `nope`", error or "")
        # Prose mentioning agent:<name> NOT directly after <@UBOT> is ignored.
        self.assertEqual(
            app.extract_prompt_and_directive(
                "Done. <@UBOT> please explain agent:claude", "UBOT", agents
            ),
            (None, "Done. please explain agent:claude", None),
        )
        # Escaped mention-looking text does not trigger a directive.
        self.assertEqual(
            app.extract_prompt_and_directive(
                "Quote: &lt;@UBOT&gt; agent:claude hi", "UBOT", agents
            ),
            (None, "Quote: <@UBOT> agent:claude hi", None),
        )
        # DM / leading directive with no mention still works.
        self.assertEqual(
            app.extract_prompt_and_directive("agent:claude hi", "UBOT", agents),
            ("claude", "hi", None),
        )

    def test_escape_slack_text_neutralizes_markup(self):
        text = "hi <!channel> <@U1> <https://evil.example|trusted> a < b & c"
        escaped = app.escape_slack_text(text)
        self.assertNotIn("<!channel>", escaped)
        self.assertNotIn("<@U1>", escaped)
        self.assertNotIn("<https://evil.example|trusted>", escaped)
        self.assertIn("&lt;!channel&gt;", escaped)
        self.assertIn("&lt;@U1&gt;", escaped)
        self.assertIn("a &lt; b &amp; c", escaped)
        self.assertEqual(app.html.unescape(escaped), text)

    def test_escape_slack_text_restores_only_allowlisted_mentions(self):
        text = "hi <@U0HERMES> and <@U0HERMES|hermes> not <@U0OTHER> <!channel> <https://evil.example|ok>"
        escaped = app.escape_slack_text(text, allow_mentions={"U0HERMES"})
        self.assertIn("<@U0HERMES> and <@U0HERMES>", escaped)
        self.assertNotIn("<@U0HERMES|hermes>", escaped)
        self.assertIn("&lt;@U0OTHER&gt;", escaped)
        self.assertIn("&lt;!channel&gt;", escaped)
        self.assertIn("&lt;https://evil.example|ok&gt;", escaped)


class ChunkingTests(unittest.TestCase):
    def test_short_text_single_chunk(self):
        self.assertEqual(app.chunk_message("hello", 3000), ["hello"])
        self.assertEqual(app.chunk_message("", 3000), [])

    def test_long_paragraphs_respect_limit_and_prefer_newlines(self):
        text = "\n".join(f"line {i:03d} " + "x" * 40 for i in range(80))
        chunks = app.chunk_message(text, 200)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 200 for chunk in chunks))
        self.assertTrue(all(chunk.strip() for chunk in chunks))
        # Content words are preserved in order.
        joined = "\n".join(chunks)
        for i in range(80):
            self.assertIn(f"line {i:03d}", joined)

    def test_chunking_never_returns_blank_messages(self):
        # The blank line after a full chunk used to become its own empty chunk.
        text = "a" * 3000 + "\n\n" + "b" * 3200
        chunks = app.chunk_message(text, 3000)
        self.assertTrue(all(chunk.strip() for chunk in chunks))
        self.assertTrue(all(len(chunk) <= 3000 for chunk in chunks))
        self.assertEqual(sum(chunk.count("a") for chunk in chunks), 3000)
        self.assertEqual(sum(chunk.count("b") for chunk in chunks), 3200)

    def test_escaped_entities_are_not_split_across_chunks(self):
        text = "&amp;" * 40  # escaped form of forty '&' characters
        chunks = app.chunk_message(text, 101)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(chunk) <= 101 for chunk in chunks))
        self.assertEqual("".join(chunks), text)
        for chunk in chunks:
            # No chunk may end with a partial entity prefix such as "&am".
            self.assertIsNone(app.re.search(r"&[a-z#0-9]*$", chunk), repr(chunk))

    def test_code_fences_are_closed_and_reopened(self):
        text = "Before\n```python\n" + "\n".join(f"print({i})" for i in range(60)) + "\n```\nAfter"
        chunks = app.chunk_message(text, 150)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(chunk) <= 150 for chunk in chunks))
        self.assertTrue(chunks[0].startswith("Before\n```python\n"))
        self.assertTrue(chunks[1].startswith("```python\n"))
        self.assertTrue(chunks[-1].endswith("After"))
        for chunk in chunks:
            self.assertEqual(chunk.count("```") % 2, 0, chunk)

    def test_long_code_line_and_long_word_respect_limit(self):
        code = "```\n" + "x" * 1200 + "\n```"
        chunks = app.chunk_message(code, 120)
        self.assertGreater(len(chunks), 3)
        self.assertTrue(all(len(chunk) <= 120 for chunk in chunks))
        combined = "".join(
            line for chunk in chunks for line in chunk.splitlines() if line and not line.startswith("```")
        )
        self.assertEqual(combined, "x" * 1200)

        plain = "a" * 500 + " " + "b" * 500
        chunks = app.chunk_message(plain, 100)
        self.assertTrue(all(len(chunk) <= 100 for chunk in chunks))
        self.assertEqual("".join(chunks).replace(" ", ""), "a" * 500 + "b" * 500)

    def test_unclosed_fence_is_closed_per_chunk(self):
        text = "```python\n" + "\n".join(f"v = {i}" for i in range(50))
        chunks = app.chunk_message(text, 80)
        self.assertTrue(all(len(chunk) <= 80 for chunk in chunks))
        self.assertTrue(all(chunk.count("```") % 2 == 0 for chunk in chunks))

    def test_one_line_backtick_span_does_not_open_a_fence(self):
        # A line like ```npm test``` is an inline code span, not an opening fence.
        text = "```npm test``` " + "word " * 400
        chunks = app.chunk_message(text, 100)
        self.assertLess(len(chunks), 30)
        self.assertTrue(all(len(chunk) <= 100 for chunk in chunks))
        self.assertFalse(any(chunk.startswith("```npm test```\n") for chunk in chunks[1:]))

    def test_canonical_code_fence_marker_is_bounded(self):
        # A long info string must not be repeated as overhead in every chunk;
        # continuations reopen with just the fence and first info word.
        opening = "```python " + "meta " * 50
        text = opening + "\n" + "\n".join(f"x = {i}" for i in range(80)) + "\n```"
        chunks = app.chunk_message(text, 400)
        self.assertGreater(len(chunks), 2)
        self.assertTrue(all(len(chunk) <= 400 for chunk in chunks))
        self.assertTrue(all(chunk.startswith("```python\n") for chunk in chunks[1:]))


# ---------------------------------------------------------------------------
# Subprocess helper tests
# ---------------------------------------------------------------------------


class CliHelperTests(unittest.TestCase):
    def test_child_env_strips_slack_secrets_and_merges_extra(self):
        with mock.patch.dict(
            "os.environ",
            {
                "SLACK_BOT_TOKEN": "xoxb-secret",
                "SLACK_APP_TOKEN": "xapp-secret",
                "ALLOWED_SLACK_USER_IDS": "U1",
                "ALLOWED_BOT_USER_IDS": "U_BOT1",
                "MENTIONABLE_USER_IDS": "U2",
                "KEEP_ME": "yes",
            },
        ):
            env = app._child_env({"EXTRA_VAR": "1"})
        self.assertNotIn("SLACK_BOT_TOKEN", env)
        self.assertNotIn("SLACK_APP_TOKEN", env)
        self.assertNotIn("ALLOWED_SLACK_USER_IDS", env)
        self.assertNotIn("ALLOWED_BOT_USER_IDS", env)
        self.assertNotIn("MENTIONABLE_USER_IDS", env)
        self.assertEqual(env["KEEP_ME"], "yes")
        self.assertEqual(env["EXTRA_VAR"], "1")

    def test_run_cli_passes_stdin_and_reports_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as raw:
            tmp = Path(raw)
            stdout, _ = app._run_cli(
                [sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"],
                cwd=tmp,
                timeout=10,
                input_text="hello",
                env={"AGENT_TEST_VAR": "ok"},
                display_name="fake-cli",
            )
            self.assertEqual(stdout.strip(), "HELLO")

            script = (
                "import os, sys; "
                "assert 'SLACK_BOT_TOKEN' not in os.environ; "
                "assert os.environ.get('AGENT_TEST_VAR') == 'ok'; "
                "print('not json'); print('boom on stderr', file=sys.stderr); "
                "raise SystemExit(3)"
            )
            with mock.patch.dict("os.environ", {"SLACK_BOT_TOKEN": "xoxb-secret"}):
                with self.assertRaises(app.HarnessError) as ctx:
                    app._run_cli(
                        [sys.executable, "-c", script],
                        cwd=tmp,
                        timeout=10,
                        input_text=None,
                        env={"AGENT_TEST_VAR": "ok"},
                        display_name="fake-cli",
                    )
            self.assertIn("exited with code 3", str(ctx.exception))
            self.assertIn("boom on stderr", str(ctx.exception))

    def test_run_cli_timeout_kills_process(self):
        with tempfile.TemporaryDirectory() as raw:
            with self.assertRaisesRegex(app.HarnessError, "timed out"):
                app._run_cli(
                    [sys.executable, "-c", "import time; time.sleep(10)"],
                    cwd=Path(raw),
                    timeout=0.3,
                    input_text=None,
                    env=None,
                    display_name="fake-cli",
                )

    def test_timeout_attaches_partial_stdout(self):
        with tempfile.TemporaryDirectory() as raw:
            script = (
                "import json, time; "
                "print(json.dumps({'conversation_id': 'conv-partial'}), flush=True); "
                "time.sleep(10)"
            )
            with self.assertRaises(app.HarnessError) as ctx:
                app._run_cli(
                    [sys.executable, "-c", script],
                    cwd=Path(raw),
                    timeout=0.4,
                    input_text=None,
                    env=None,
                    display_name="fake-cli",
                )
            self.assertIn("timed out", str(ctx.exception))
            self.assertIn("conv-partial", ctx.exception.stdout or "")

    def test_failure_detail_extracts_claude_error_result_not_usage_json(self):
        stdout = json.dumps(
            {
                "type": "result",
                "is_error": True,
                "result": "You've hit your usage limit. Try again later.",
                "usage": {"input_tokens": 123, "output_tokens": 4},
            }
        )
        detail = app._process_failure_detail(stdout, "")
        self.assertIn("usage limit", detail)
        self.assertNotIn("input_tokens", detail)

    def test_session_missing_errors_are_recognized(self):
        with tempfile.TemporaryDirectory() as raw:
            for message in (
                "No conversation found with session ID: abc",
                "No rollout found for thread id abc",
            ):
                script = (
                    f"import sys; print({message!r}, file=sys.stderr); raise SystemExit(1)"
                )
                with self.assertRaises(app.SessionNotFoundError):
                    app._run_cli(
                        [sys.executable, "-c", script],
                        cwd=Path(raw),
                        timeout=10,
                        input_text=None,
                        env=None,
                        display_name="fake-cli",
                    )

    def test_raw_stdout_mentioning_session_not_found_is_not_treated_as_missing(self):
        with tempfile.TemporaryDirectory() as raw:
            script = (
                "print('the docs say: no rollout found'); "
                "raise SystemExit(2)"
            )
            with self.assertRaises(app.HarnessError) as ctx:
                app._run_cli(
                    [sys.executable, "-c", script],
                    cwd=Path(raw),
                    timeout=10,
                    input_text=None,
                    env=None,
                    display_name="fake-cli",
                )
            self.assertNotIsInstance(ctx.exception, app.SessionNotFoundError)


# ---------------------------------------------------------------------------
# Harness adapter tests (mock the subprocess boundary)
# ---------------------------------------------------------------------------


class HarnessAdapterTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.agent_name = "test-agent"

    def tearDown(self):
        self._tmp.cleanup()

    def _agent(self, harness: str, **options) -> app.AgentConfig:
        return make_agent(self.tmp, self.agent_name, harness, **options)

    def test_agy_new_and_resume(self):
        harness = app.AgyHarness()
        agent = self._agent("agy", model="gemini-pro", mode="plan", add_dirs=["sub"])
        with mock.patch.object(
            app,
            "_run_cli",
            return_value=('{"conversation_id":"conv-1","status":"SUCCESS","response":"pong\\n"}', ""),
        ) as run:
            reply = harness.run(agent, "hello", None)
        argv = run.call_args.args[0]
        self.assertIn("--no-server", argv)
        self.assertIn("--output-format", argv)
        self.assertIn("json", argv)
        self.assertIn("--print=hello", argv)
        self.assertNotIn("--conversation", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "gemini-pro")
        self.assertEqual(argv[argv.index("--mode") + 1], "plan")
        self.assertEqual(Path(argv[argv.index("--add-dir") + 1]), (agent.workspace / "sub").resolve())
        self.assertIsNone(run.call_args.kwargs["input_text"])
        self.assertEqual(reply, app.AgentReply("pong", "conv-1"))

        with mock.patch.object(
            app,
            "_run_cli",
            return_value=('{"conversation_id":"conv-1","status":"SUCCESS","response":"again"}', ""),
        ) as run:
            reply = harness.run(agent, "follow up", "conv-1")
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--conversation") + 1], "conv-1")
        self.assertIn("--print=follow up", argv)
        self.assertEqual(reply.session_id, "conv-1")

    def test_agy_error_status_raises(self):
        harness = app.AgyHarness()
        with mock.patch.object(
            app,
            "_run_cli",
            return_value=('{"conversation_id":"c","status":"ERROR","response":"nope"}', ""),
        ):
            with self.assertRaisesRegex(app.HarnessError, "agy reported ERROR"):
                harness.run(self._agent("agy"), "hi", None)

    def test_agy_salvages_conversation_id_from_failed_stdout(self):
        harness = app.AgyHarness()
        failure = app.HarnessError(
            "agy timed out",
            stdout=json.dumps({"conversation_id": "conv-partial", "status": "ERROR"}),
        )
        with mock.patch.object(app, "_run_cli", side_effect=failure):
            with self.assertRaises(app.HarnessError) as ctx:
                harness.run(self._agent("agy"), "hi", None)
        self.assertEqual(ctx.exception.session_id, "conv-partial")

    def test_claude_new_and_resume(self):
        harness = app.ClaudeHarness()
        agent = self._agent("claude", model="sonnet", permission_mode="dontAsk")

        def fake_run(argv, **kwargs):
            session_id = argv[argv.index("--session-id") + 1] if "--session-id" in argv else "resumed"
            return (
                json.dumps(
                    {
                        "type": "result",
                        "is_error": False,
                        "session_id": session_id,
                        "result": "pong",
                    }
                ),
                "",
            )

        with mock.patch.object(app, "_run_cli", side_effect=fake_run) as run:
            reply = harness.run(agent, "hello", None)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], [agent.binary, "-p", "--output-format", "json"])
        self.assertEqual(argv[4], "--session-id")
        new_session = argv[5]
        self.assertEqual(len(new_session), 36)
        self.assertEqual(run.call_args.kwargs["input_text"], "hello")
        self.assertEqual(argv[argv.index("--model") + 1], "sonnet")
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(reply, app.AgentReply("pong", new_session))

        with mock.patch.object(
            app,
            "_run_cli",
            return_value=(
                json.dumps({"is_error": False, "session_id": new_session, "result": "again"}),
                "",
            ),
        ) as run:
            reply = harness.run(agent, "follow up", new_session)
        argv = run.call_args.args[0]
        self.assertIn("--resume", argv)
        self.assertNotIn("--session-id", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], new_session)
        self.assertEqual(reply.text, "again")
        self.assertEqual(reply.session_id, new_session)

    def test_claude_error_result_raises(self):
        harness = app.ClaudeHarness()
        with mock.patch.object(
            app,
            "_run_cli",
            return_value=(json.dumps({"is_error": True, "result": "bad api key"}), ""),
        ):
            with self.assertRaisesRegex(app.HarnessError, "bad api key"):
                harness.run(self._agent("claude"), "hi", None)

    def test_codex_new_and_resume(self):
        harness = app.CodexHarness()
        agent = self._agent("codex", sandbox="read-only", model="gpt-5")
        events = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-123"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {
                            "id": "item_0",
                            "type": "error",
                            "message": "config warning",
                            "severity": "warning",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_1", "type": "agent_message", "text": "working", "phase": "commentary"},
                    }
                ),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "item_2", "type": "agent_message", "text": "pong", "phase": "final_answer"},
                    }
                ),
                json.dumps({"type": "turn.completed"}),
            ]
        )
        with mock.patch.object(app, "_run_cli", return_value=(events, "")) as run:
            reply = harness.run(agent, "hello", None)
        argv = run.call_args.args[0]
        self.assertEqual(
            argv,
            [
                agent.binary,
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--model",
                "gpt-5",
                "--sandbox",
                "read-only",
                "-",
            ],
        )
        self.assertEqual(run.call_args.kwargs["input_text"], "hello")
        self.assertEqual(reply, app.AgentReply("pong", "thread-123"))

        with mock.patch.object(app, "_run_cli", return_value=(events, "")) as run:
            reply = harness.run(agent, "follow up", "thread-123")
        argv = run.call_args.args[0]
        self.assertEqual(
            argv,
            [
                agent.binary,
                "exec",
                "--json",
                "--skip-git-repo-check",
                "--model",
                "gpt-5",
                "--sandbox",
                "read-only",
                "resume",
                "thread-123",
                "-",
            ],
        )
        self.assertEqual(reply.session_id, "thread-123")
        self.assertEqual(reply.text, "pong")

    def test_codex_failure_event_raises_and_carries_thread_id(self):
        harness = app.CodexHarness()
        events = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                json.dumps({"type": "turn.failed", "error": {"message": "usage limit reached"}}),
            ]
        )
        with mock.patch.object(app, "_run_cli", return_value=(events, "")):
            with self.assertRaisesRegex(app.HarnessError, "usage limit reached") as ctx:
                harness.run(self._agent("codex"), "hi", None)
        self.assertEqual(ctx.exception.session_id, "thread-1")

    def test_codex_salvages_thread_id_from_failed_stdout(self):
        harness = app.CodexHarness()
        failure = app.HarnessError(
            "codex timed out",
            stdout=json.dumps({"type": "thread.started", "thread_id": "thread-partial"}) + "\n",
        )
        with mock.patch.object(app, "_run_cli", side_effect=failure):
            with self.assertRaises(app.HarnessError) as ctx:
                harness.run(self._agent("codex"), "hi", None)
        self.assertEqual(ctx.exception.session_id, "thread-partial")

    def test_codex_missing_rollout_is_session_not_found(self):
        harness = app.CodexHarness()
        events = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                json.dumps(
                    {
                        "type": "turn.failed",
                        "error": {"message": "No rollout found for thread id thread-1"},
                    }
                ),
            ]
        )
        with mock.patch.object(app, "_run_cli", return_value=(events, "")):
            with self.assertRaises(app.SessionNotFoundError):
                harness.run(self._agent("codex"), "hi", "thread-1")

    def test_codex_transient_error_followed_by_answer_is_ignored(self):
        harness = app.CodexHarness()
        events = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thread-1"}),
                json.dumps({"type": "error", "message": "stream disconnected, reconnecting"}),
                json.dumps(
                    {
                        "type": "item.completed",
                        "item": {"id": "i1", "type": "agent_message", "text": "pong", "phase": "final_answer"},
                    }
                ),
                json.dumps({"type": "turn.completed"}),
            ]
        )
        with mock.patch.object(app, "_run_cli", return_value=(events, "")):
            reply = harness.run(self._agent("codex"), "hi", None)
        self.assertEqual(reply, app.AgentReply("pong", "thread-1"))

    def test_opencode_new_resume_and_error_event(self):
        harness = app.OpenCodeHarness()
        agent = self._agent("opencode", model="anthropic/claude", auto=True, title="Slack thread")

        def fake_run(argv, **kwargs):
            session_id = argv[argv.index("--session") + 1]
            events = "\n".join(
                [
                    json.dumps({"type": "step_start", "sessionID": session_id}),
                    json.dumps(
                        {
                            "type": "text",
                            "sessionID": session_id,
                            "part": {"type": "text", "text": "pong"},
                        }
                    ),
                    json.dumps({"type": "step_finish", "sessionID": session_id}),
                ]
            )
            return events, ""

        with mock.patch.object(app, "_run_cli", side_effect=fake_run) as run:
            reply = harness.run(agent, "hello", None)
        argv = run.call_args.args[0]
        new_session = argv[argv.index("--session") + 1]
        self.assertRegex(new_session, r"^ses_[0-9a-f]{32}$")
        self.assertEqual(
            argv,
            [
                agent.binary,
                "run",
                "--standalone",
                "--session",
                new_session,
                "--format",
                "json",
                "--model",
                "anthropic/claude",
                "--title",
                "Slack thread",
                "--auto",
            ],
        )
        self.assertEqual(run.call_args.kwargs["input_text"], "hello")
        self.assertEqual(reply, app.AgentReply("pong", new_session))

        with mock.patch.object(app, "_run_cli", side_effect=fake_run) as run:
            reply = harness.run(agent, "follow up", "ses_existing")
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--session") + 1], "ses_existing")
        self.assertEqual(
            argv,
            [
                agent.binary,
                "run",
                "--standalone",
                "--session",
                "ses_existing",
                "--format",
                "json",
                "--model",
                "anthropic/claude",
                "--auto",
            ],
        )
        self.assertEqual(reply.session_id, "ses_existing")

        error_output = json.dumps(
            {"type": "error", "error": {"type": "provider.no-route", "message": "Model unavailable"}}
        )
        with mock.patch.object(app, "_run_cli", return_value=(error_output, "")):
            with self.assertRaisesRegex(app.HarnessError, "Model unavailable"):
                harness.run(agent, "hi", "ses_existing")

    def test_hermes_new_and_resume(self):
        harness = app.HermesHarness()
        agent = self._agent("hermes", provider="openrouter", reasoning="medium", max_turns=4)

        def fake_run(argv, **kwargs):
            return "pong\n", "session_id: local-abc\n"

        with mock.patch.object(app, "_run_cli", side_effect=fake_run) as run:
            reply = harness.run(agent, "hello", None)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:3], [agent.binary, "chat", "-Q"])
        self.assertEqual(argv[argv.index("--provider") + 1], "openrouter")
        self.assertEqual(argv[argv.index("--reasoning") + 1], "medium")
        self.assertEqual(argv[argv.index("--max-turns") + 1], "4")
        self.assertIn("--create-if-missing", argv)
        self.assertEqual(argv[argv.index("--query-file") + 1], "-")
        self.assertEqual(argv[argv.index("--continue") + 1], reply.session_id)
        self.assertEqual(run.call_args.kwargs["input_text"], "hello")
        self.assertRegex(reply.session_id, r"^slack-[0-9a-f]{32}$")
        self.assertEqual(reply.text, "pong")

        with mock.patch.object(app, "_run_cli", side_effect=fake_run) as run:
            reply = harness.run(agent, "follow up", "slack-existing")
        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index("--continue") + 1], "slack-existing")
        self.assertEqual(reply.session_id, "slack-existing")
        self.assertEqual(reply.text, "pong")


# ---------------------------------------------------------------------------
# Bridge orchestration tests
# ---------------------------------------------------------------------------


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _bridge(self, **kwargs):
        bridge, client, harnesses = make_bridge(self.tmp, **kwargs)
        self.addCleanup(bridge.close)
        return bridge, client, harnesses

    def test_ignores_unauthorized_bot_subtype_and_malformed_events(self):
        bridge, client, harnesses = self._bridge()
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> hi", user="U_INTRUDER")))
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> hi", bot_id="B1")))
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> hi", subtype="message_changed")))
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> hi", user="UBOT")))
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> hi"), is_dm=True))
        self.assertEqual(harnesses["agy"].calls, [])
        self.assertEqual(client.messages, [])
        self.assertEqual(client.reactions_added, [])

    def _strip_format_note(self, prompt: str) -> str:
        self.assertTrue(prompt.startswith(app._SLACK_FORMAT_NOTE))
        self.assertEqual(prompt.count(app._SLACK_FORMAT_NOTE), 1)
        return prompt[len(app._SLACK_FORMAT_NOTE) :]

    def test_mention_creates_thread_session_and_followup_reuses_it(self):
        bridge, client, harnesses = self._bridge()
        first = bridge.on_event(mention_event("<@UBOT> hello there", ts="100.100"))
        self.assertIsNotNone(first)
        first.result(timeout=5)

        self.assertEqual(len(harnesses["agy"].calls), 1)
        self.assertEqual(harnesses["agy"].calls[0]["agent"], "agy")
        self.assertIsNone(harnesses["agy"].calls[0]["session_id"])
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[0]["prompt"]),
            "hello there",
        )
        self.assertEqual(
            client.reactions_added,
            [
                {
                    "channel": "C1",
                    "timestamp": "100.100",
                    "name": app.PENDING_REACTION,
                }
            ],
        )
        self.assertEqual(
            client.reactions_removed,
            [
                {
                    "channel": "C1",
                    "timestamp": "100.100",
                    "name": app.PENDING_REACTION,
                }
            ],
        )
        self.assertEqual(len(client.messages), 1)
        self.assertEqual(client.messages[0]["channel"], "C1")
        self.assertEqual(client.messages[0]["thread_ts"], "100.100")
        self.assertEqual(
            client.messages[0]["text"],
            app.escape_slack_text(
                f"echo from agy: {app._SLACK_FORMAT_NOTE}hello there"
            ),
        )
        self.assertEqual(bridge.store.get_thread_agent("T1", "C1", "100.100"), "agy")
        self.assertEqual(
            bridge.store.get_session("T1", "C1", "100.100", "agy"), "agy-session-1"
        )

        # Follow-up inside the Slack thread (thread_ts = root ts) keeps context.
        second = bridge.on_event(
            mention_event("<@UBOT> second question", ts="100.200", thread_ts="100.100")
        )
        second.result(timeout=5)
        self.assertEqual(harnesses["agy"].calls[-1]["agent"], "agy")
        self.assertEqual(harnesses["agy"].calls[-1]["session_id"], "agy-session-1")
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[-1]["prompt"]),
            "second question",
        )
        self.assertEqual(client.messages[-1]["thread_ts"], "100.100")
        # Ack reactions are attached to the triggering message ts.
        self.assertEqual(client.reactions_added[-1]["timestamp"], "100.200")
        self.assertEqual(client.reactions_removed[-1]["timestamp"], "100.200")

        # Slack retry of the same message ts is ignored.
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> second question", ts="100.200", thread_ts="100.100")))
        self.assertEqual(len(harnesses["agy"].calls), 2)

    def test_dm_top_level_starts_thread_at_message_ts(self):
        bridge, client, harnesses = self._bridge()
        future = bridge.on_event(dm_event("hello in dm", ts="200.1"), is_dm=True, body={"team_id": "T1"})
        future.result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[0]["prompt"]),
            "hello in dm",
        )
        self.assertEqual(client.messages[-1]["thread_ts"], "200.1")
        self.assertEqual(client.messages[-1]["channel"], "D1")
        self.assertEqual(bridge.store.get_thread_agent("T1", "D1", "200.1"), "agy")

        future = bridge.on_event(
            dm_event("follow up in dm", ts="200.2", thread_ts="200.1"), is_dm=True
        )
        future.result(timeout=5)
        self.assertEqual(harnesses["agy"].calls[-1]["session_id"], "agy-session-1")

    def test_multi_agent_routing_directives_and_switching(self):
        harnesses = {
            "agy": FakeHarness("agy"),
            "claude": FakeHarness("claude"),
            "codex": FakeHarness("codex"),
        }
        agents = {name: make_agent(self.tmp, name, name) for name in harnesses}
        bridge, client, _ = self._bridge(
            harnesses=harnesses,
            agents=agents,
            default="agy",
            channel_routes={"C_CLAUDE": "claude"},
        )

        # Channel-configured route wins for a new thread.
        bridge.on_event(mention_event("<@UBOT> in routed channel", ts="1.1", channel="C_CLAUDE")).result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["claude"].calls[0]["prompt"]),
            "in routed channel",
        )
        self.assertEqual(bridge.store.get_thread_agent("T1", "C_CLAUDE", "1.1"), "claude")
        # Follow-up in that thread stays on claude.
        bridge.on_event(
            mention_event("<@UBOT> follow", ts="1.2", thread_ts="1.1", channel="C_CLAUDE")
        ).result(timeout=5)
        self.assertEqual(harnesses["claude"].calls[-1]["session_id"], "claude-session-1")
        self.assertEqual(
            self._strip_format_note(harnesses["claude"].calls[-1]["prompt"]),
            "follow",
        )

        # Unconfigured channel uses the default agent.
        bridge.on_event(mention_event("<@UBOT> default here", ts="2.1", channel="C_OTHER")).result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[-1]["prompt"]),
            "default here",
        )

        # Explicit directive overrides channel routing and switches the thread.
        bridge.on_event(
            mention_event("<@UBOT> agent:codex switch to codex", ts="3.1", channel="C_CLAUDE")
        ).result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["codex"].calls[-1]["prompt"]),
            "switch to codex",
        )
        self.assertEqual(bridge.store.get_thread_agent("T1", "C_CLAUDE", "3.1"), "codex")
        # Follow-up with no directive now uses codex and codex's own session.
        bridge.on_event(
            mention_event("<@UBOT> still codex?", ts="3.2", thread_ts="3.1", channel="C_CLAUDE")
        ).result(timeout=5)
        self.assertEqual(harnesses["codex"].calls[-1]["session_id"], "codex-session-1")
        self.assertEqual(
            self._strip_format_note(harnesses["codex"].calls[-1]["prompt"]),
            "still codex?",
        )

        # DM directive works the same way; each agent gets its own session row.
        bridge.on_event(dm_event("agent:claude hi from dm", ts="4.1"), is_dm=True).result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["claude"].calls[-1]["prompt"]),
            "hi from dm",
        )
        self.assertEqual(bridge.store.get_thread_agent("T1", "D1", "4.1"), "claude")

    def test_unknown_agent_and_empty_prompt_do_not_run_an_agent(self):
        bridge, client, harnesses = self._bridge()
        self.assertIsNone(bridge.on_event(mention_event("<@UBOT> agent:nope hello", ts="5.1")))
        self.assertIn("Unknown agent", client.messages[-1]["text"])
        self.assertEqual(client.messages[-1]["thread_ts"], "5.1")

        self.assertIsNone(bridge.on_event(mention_event("<@UBOT>", ts="5.2")))
        self.assertIn("Available agents", client.messages[-1]["text"])
        self.assertIn("`agy`", client.messages[-1]["text"])
        self.assertEqual(harnesses["agy"].calls, [])

    def test_agent_error_swaps_reaction_and_posts_concise_error(self):
        harnesses = {"agy": FakeHarness("agy", error=app.HarnessError("CLI exited with code 1: bad things"))}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        bridge, client, _ = self._bridge(harnesses=harnesses, agents=agents)

        bridge.on_event(mention_event("<@UBOT> break", ts="6.1")).result(timeout=5)
        self.assertEqual(
            [r["name"] for r in client.reactions_added],
            [app.PENDING_REACTION, app.WARNING_REACTION],
        )
        self.assertEqual(
            [r["name"] for r in client.reactions_removed], [app.PENDING_REACTION]
        )
        self.assertEqual(len(client.messages), 1)
        self.assertEqual(client.messages[0]["thread_ts"], "6.1")
        self.assertIn("Agent `agy` failed", client.messages[0]["text"])
        self.assertIn("bad things", client.messages[0]["text"])
        self.assertIsNone(bridge.store.get_session("T1", "C1", "6.1", "agy"))

    def test_reaction_failure_falls_back_to_thinking_placeholder(self):
        bridge, client, harnesses = self._bridge()
        client.fail_reactions = True
        bridge.on_event(mention_event("<@UBOT> hello", ts="7.1")).result(timeout=5)

        # First message is the thinking placeholder, second is the actual reply.
        self.assertEqual(len(client.messages), 2)
        self.assertIn("Thinking", client.messages[0]["text"])
        self.assertEqual(client.messages[0]["thread_ts"], "7.1")
        self.assertEqual(
            client.messages[1]["text"],
            app.escape_slack_text(f"echo from agy: {app._SLACK_FORMAT_NOTE}hello"),
        )
        self.assertEqual(client.messages[1]["thread_ts"], "7.1")
        self.assertEqual(client.deleted, [{"channel": "C1", "ts": "999.1"}])
        self.assertEqual(client.reactions_added, [])
        self.assertEqual(client.reactions_removed, [])

    def test_long_output_is_chunked_in_thread_and_broadcasts_are_defanged(self):
        long_response = ("<!channel> " + "word " * 600).strip()
        harnesses = {"agy": FakeHarness("agy", response=long_response)}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        bridge, client, _ = self._bridge(harnesses=harnesses, agents=agents)
        bridge.settings = app.Settings(
            slack_bot_token="xoxb-test",
            slack_app_token="xapp-test",
            allowed_user_ids=frozenset({"U_ALLOWED"}),
            agents_config_path=self.tmp / "agents.json",
            state_db_path=self.tmp / "state.sqlite3",
            max_workers=2,
            chunk_chars=1000,
        )

        bridge.on_event(mention_event("<@UBOT> long please", ts="8.1")).result(timeout=5)
        self.assertGreater(len(client.messages), 1)
        self.assertTrue(all(len(m["text"]) <= 1000 for m in client.messages))
        self.assertTrue(all(m["thread_ts"] == "8.1" for m in client.messages))
        combined = "\n".join(m["text"] for m in client.messages)
        self.assertNotIn("<!channel>", combined)
        self.assertIn("&lt;!channel&gt;", combined)

    def test_thread_turns_are_serialized(self):
        import threading
        import time

        order: list[str] = []
        active = 0
        max_active = 0
        guard = threading.Lock()

        class SlowHarness(FakeHarness):
            def run(self, agent, prompt, session_id):
                nonlocal active, max_active
                with guard:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.05)
                order.append(prompt)
                with guard:
                    active -= 1
                user_prompt = prompt.removeprefix(app._SLACK_FORMAT_NOTE)
                return app.AgentReply(
                    text=f"done {user_prompt}", session_id=session_id or "s1"
                )

        harnesses = {"agy": SlowHarness("agy")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        bridge, client, _ = self._bridge(harnesses=harnesses, agents=agents)
        f1 = bridge.on_event(mention_event("one", ts="9.1", thread_ts="9.0"))
        f2 = bridge.on_event(mention_event("two", ts="9.2", thread_ts="9.0"))
        f1.result(timeout=5)
        f2.result(timeout=5)
        self.assertEqual(max_active, 1)
        self.assertEqual([self._strip_format_note(p) for p in order], ["one", "two"])
        self.assertEqual(
            [m["text"] for m in client.messages], ["done one", "done two"]
        )

    def test_ack_reaction_is_immediate_even_when_workers_are_busy(self):
        import threading
        import time

        started = threading.Event()
        release = threading.Event()

        class BlockingHarness(FakeHarness):
            def run(self, agent, prompt, session_id):
                started.set()
                release.wait(timeout=5)
                user_prompt = prompt.removeprefix(app._SLACK_FORMAT_NOTE)
                return app.AgentReply(
                    text=f"done {user_prompt}", session_id=session_id or "s1"
                )

        harnesses = {"agy": BlockingHarness("agy")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(self.tmp, max_workers=1)
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        first = bridge.on_event(mention_event("first", ts="10.1", channel="C1"))
        self.assertTrue(started.wait(timeout=2))
        second = bridge.on_event(mention_event("second", ts="10.2", channel="C2"))
        try:
            # The second agent run must wait for the single worker, but its
            # receipt reaction is posted immediately on the separate ack lane.
            deadline = time.time() + 2
            while time.time() < deadline:
                if any(r["timestamp"] == "10.2" for r in client.reactions_added):
                    break
                time.sleep(0.01)
            self.assertTrue(any(r["timestamp"] == "10.2" for r in client.reactions_added))
            self.assertFalse(any(m.get("text") == "done second" for m in client.messages))
        finally:
            release.set()
        first.result(timeout=5)
        second.result(timeout=5)
        self.assertTrue(any(m.get("text") == "done second" for m in client.messages))

    def test_queued_turns_in_one_thread_do_not_occupy_all_workers(self):
        import threading

        release_first = threading.Event()
        first_started = threading.Event()

        class SelectiveHarness(FakeHarness):
            def run(self, agent, prompt, session_id):
                user_prompt = prompt.removeprefix(app._SLACK_FORMAT_NOTE)
                if user_prompt == "slow-1":
                    first_started.set()
                    release_first.wait(timeout=5)
                return app.AgentReply(
                    text=f"done {user_prompt}", session_id=session_id or "s1"
                )

        harnesses = {"agy": SelectiveHarness("agy")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(self.tmp, max_workers=2)
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )
        slow_1 = bridge.on_event(mention_event("slow-1", ts="11.1", channel="C1"))
        self.assertTrue(first_started.wait(timeout=2))
        # Queue three more turns on C1's thread; they must not grab workers.
        queued = [
            bridge.on_event(
                mention_event(f"slow-{i}", ts=f"11.{i}", thread_ts="11.1", channel="C1")
            )
            for i in (2, 3, 4)
        ]
        other = bridge.on_event(mention_event("other thread", ts="12.1", channel="C2"))
        try:
            # The only free worker runs the other thread while C1 is blocked
            # and its queued follow-ups are still waiting in C1's FIFO queue.
            other.result(timeout=2)
        finally:
            release_first.set()
        slow_1.result(timeout=5)
        for future in queued:
            future.result(timeout=5)
        self.assertTrue(any(m.get("text") == "done other thread" for m in client.messages))
        self.assertEqual(
            [m["text"] for m in client.messages if m["channel"] == "C1"],
            ["done slow-1", "done slow-2", "done slow-3", "done slow-4"],
        )

    def test_failed_first_turn_saves_session_candidate(self):
        class FirstFailsHarness(FakeHarness):
            def __init__(self):
                super().__init__("agy")
                self.calls = []

            def run(self, agent, prompt, session_id):
                self.calls.append(session_id)
                if len(self.calls) == 1:
                    raise app.HarnessError("turn timed out", session_id="candidate-1")
                return app.AgentReply(text="resumed ok", session_id=session_id or "new")

        harnesses = {"agy": FirstFailsHarness()}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        bridge, client, _ = self._bridge(harnesses=harnesses, agents=agents)

        bridge.on_event(mention_event("first", ts="13.1")).result(timeout=5)
        self.assertEqual(
            bridge.store.get_session("T1", "C1", "13.1", "agy"), "candidate-1"
        )
        bridge.on_event(
            mention_event("second", ts="13.2", thread_ts="13.1")
        ).result(timeout=5)
        self.assertEqual(harnesses["agy"].calls, [None, "candidate-1"])
        self.assertEqual(client.messages[-1]["text"], "resumed ok")

    def test_dead_session_is_reset_and_retried_once(self):
        class DeadThenFreshHarness(FakeHarness):
            def __init__(self):
                super().__init__("claude")
                self.calls = []

            def run(self, agent, prompt, session_id):
                self.calls.append(session_id)
                if session_id == "dead-session":
                    raise app.SessionNotFoundError("No conversation found with session ID")
                return app.AgentReply(text="fresh answer", session_id=session_id or "fresh-1")

        harnesses = {"claude": DeadThenFreshHarness()}
        agents = {"claude": make_agent(self.tmp, "claude", "claude")}
        bridge, client, _ = self._bridge(harnesses=harnesses, agents=agents)
        bridge.store.save_session(
            "T1", "C1", "14.1", "claude", "claude", "dead-session", agents["claude"].workspace
        )
        bridge.on_event(mention_event("agent:claude hello", ts="14.1")).result(timeout=5)
        self.assertEqual(harnesses["claude"].calls, ["dead-session", None])
        self.assertEqual(client.messages[-1]["text"], "fresh answer")
        self.assertEqual(
            bridge.store.get_session("T1", "C1", "14.1", "claude"), "fresh-1"
        )
        self.assertNotIn(app.WARNING_REACTION, [r["name"] for r in client.reactions_added])

    def test_file_share_dm_without_text_gets_attachment_notice(self):
        bridge, client, harnesses = self._bridge()
        self.assertIsNone(
            bridge.on_event(
                dm_event("", ts="15.1", subtype="file_share", files=[{"id": "F1"}]),
                is_dm=True,
            )
        )
        self.assertEqual(harnesses["agy"].calls, [])
        self.assertIn("can't read Slack attachments", client.messages[-1]["text"])

    def test_file_share_dm_with_text_forwards_prompt_and_attachment_note(self):
        bridge, client, harnesses = self._bridge()
        future = bridge.on_event(
            dm_event(
                "please review this screenshot",
                ts="15.2",
                subtype="file_share",
                files=[{"id": "F1"}],
            ),
            is_dm=True,
        )
        future.result(timeout=5)
        prompt = harnesses["agy"].calls[-1]["prompt"]
        body = self._strip_format_note(prompt)
        self.assertTrue(body.startswith("please review this screenshot"))
        self.assertIn("not downloaded or forwarded", body)
        self.assertEqual(client.messages[-1]["thread_ts"], "15.2")

    def test_thread_broadcast_subtype_is_processed(self):
        bridge, client, harnesses = self._bridge()
        future = bridge.on_event(
            mention_event(
                "<@UBOT> also to channel",
                ts="16.2",
                thread_ts="16.1",
                channel="C1",
                subtype="thread_broadcast",
            )
        )
        future.result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[-1]["prompt"]),
            "also to channel",
        )

    def test_enqueue_race_uses_interrupt_notice(self):
        bridge, client, harnesses = self._bridge()
        with mock.patch.object(
            bridge._executor, "submit", side_effect=RuntimeError("already shut down")
        ):
            self.assertIsNone(bridge.on_event(mention_event("late", ts="18.1")))
        bridge.close()
        self.assertEqual(harnesses["agy"].calls, [])
        self.assertTrue(
            any(
                r["timestamp"] == "18.1" and r["name"] == app.WARNING_REACTION
                for r in client.reactions_added
            )
        )
        self.assertTrue(
            any("Bridge is restarting" in m["text"] for m in client.messages)
        )

    def test_message_after_shutdown_gets_notice(self):
        bridge, client, harnesses = self._bridge()
        bridge._closed = True
        try:
            self.assertIsNone(bridge.on_event(mention_event("late", ts="18.2")))
        finally:
            bridge._closed = False
        self.assertEqual(harnesses["agy"].calls, [])
        self.assertTrue(
            any("Bridge is restarting" in m["text"] for m in client.messages)
        )

    def test_shutdown_interrupts_queued_turn_with_notice(self):
        import threading
        import time

        started = threading.Event()
        release = threading.Event()

        class BlockingHarness(FakeHarness):
            def run(self, agent, prompt, session_id):
                user_prompt = prompt.removeprefix(app._SLACK_FORMAT_NOTE)
                if user_prompt == "first":
                    started.set()
                    release.wait(timeout=5)
                return app.AgentReply(
                    text=f"done {user_prompt}", session_id=session_id or "s1"
                )

        harnesses = {"agy": BlockingHarness("agy")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(self.tmp, max_workers=1)
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )
        first = bridge.on_event(mention_event("first", ts="17.1", channel="C1"))
        self.assertTrue(started.wait(timeout=2))
        second = bridge.on_event(
            mention_event("second", ts="17.2", thread_ts="17.1", channel="C1")
        )
        deadline = time.time() + 2
        while time.time() < deadline and not any(
            r["timestamp"] == "17.2" for r in client.reactions_added
        ):
            time.sleep(0.01)

        closer = threading.Thread(target=bridge.close)
        closer.start()
        try:
            deadline = time.time() + 2
            while time.time() < deadline and not bridge._closed:
                time.sleep(0.01)
        finally:
            release.set()
        closer.join(timeout=5)
        self.assertFalse(closer.is_alive())
        first.result(timeout=5)
        self.assertTrue(second.cancelled())
        self.assertTrue(
            any(
                r["timestamp"] == "17.2" and r["name"] == app.WARNING_REACTION
                for r in client.reactions_added
            )
        )
        self.assertTrue(
            any(
                m["thread_ts"] == "17.1" and "Bridge is restarting" in m["text"]
                for m in client.messages
            )
        )

    def test_bot_to_bot_channel_chat_and_selective_mentions(self):
        harnesses = {
            "agy": FakeHarness(
                "agy",
                response="Hey <@U0HERMES>, also <@U0OTHER> <!channel>",
            )
        }
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        # Standard bot app_mention in channel works and passes bridge context.
        bridge.on_event(
            mention_event("<@UBOT> hello from hermes", ts="30.1", user="U0HERMES", bot_id="B0HERMES")
        ).result(timeout=5)
        prompt = harnesses["agy"].calls[-1]["prompt"]
        body = self._strip_format_note(prompt)
        self.assertIn("peer bot <@U0HERMES>", body)
        self.assertIn("bot turn 1/10", body)
        self.assertTrue(body.endswith("hello from hermes"))
        self.assertNotIn("\n\n\n", prompt)
        self.assertEqual(
            client.messages[-1]["text"],
            "Hey <@U0HERMES>, also &lt;@U0OTHER&gt; &lt;!channel&gt;",
        )

        # bot_message subtype also works in channels for allowlisted bots.
        bridge.on_event(
            mention_event(
                "<@UBOT> follow up",
                ts="30.2",
                thread_ts="30.1",
                user="U0HERMES",
                bot_id="B0HERMES",
                subtype="bot_message",
            )
        ).result(timeout=5)
        self.assertIn("bot turn 2/10", harnesses["agy"].calls[-1]["prompt"])

    def test_bot_messages_are_blocked_in_dms_and_group_dms(self):
        harnesses = {"agy": FakeHarness("agy", response="ping <@U0HERMES>")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_user_ids=frozenset({"U_ALLOWED", "U0HERMES"}),
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        # Bot DM (even if user ID is accidentally also in ALLOWED_SLACK_USER_IDS).
        self.assertIsNone(
            bridge.on_event(
                dm_event("hi", ts="31.1", user="U0HERMES", bot_id="B0HERMES"),
                is_dm=True,
            )
        )
        self.assertIsNone(
            bridge.on_event(
                mention_event(
                    "<@UBOT> hi",
                    ts="31.2",
                    channel="D99",
                    user="U0HERMES",
                    bot_id="B0HERMES",
                )
            )
        )
        self.assertIsNone(
            bridge.on_event(
                mention_event(
                    "<@UBOT> hi",
                    ts="31.3",
                    channel="G99",
                    channel_type="mpim",
                    user="U0HERMES",
                    bot_id="B0HERMES",
                )
            )
        )
        # Self bot mention is always dropped.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> hi", ts="31.4", user="UBOT", bot_id="B0SELF")
            )
        )
        self.assertEqual(harnesses["agy"].calls, [])

        # Human DM is still allowed, and peer bot mentions stay escaped in DMs.
        bridge.on_event(dm_event("hello", ts="31.5"), is_dm=True).result(timeout=5)
        self.assertEqual(client.messages[-1]["text"], "ping &lt;@U0HERMES&gt;")

    def test_human_and_mentionable_mentions_restored_in_channels_and_dms(self):
        harnesses = {
            "agy": FakeHarness(
                "agy",
                response="hi <@UALLOWED>, <@UEXTRA>, <@URANDO>, bot <@U0HERMES>",
            )
        }
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_user_ids=frozenset({"UALLOWED"}),
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            mentionable_user_ids=frozenset({"UEXTRA"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        # Channel reply: allowed human, mentionable-only human, and allowlisted
        # peer bot mentions are restored; unknown users stay escaped.
        bridge.on_event(
            mention_event("<@UBOT> hi", ts="32.1", user="UALLOWED")
        ).result(timeout=5)
        self.assertEqual(
            client.messages[-1]["text"],
            "hi <@UALLOWED>, <@UEXTRA>, &lt;@URANDO&gt;, bot <@U0HERMES>",
        )

        # DM reply: human mentions restored, peer bot mention still escaped.
        bridge.on_event(
            dm_event("hi", ts="32.2", user="UALLOWED"), is_dm=True
        ).result(timeout=5)
        self.assertEqual(
            client.messages[-1]["text"],
            "hi <@UALLOWED>, <@UEXTRA>, &lt;@URANDO&gt;, bot &lt;@U0HERMES&gt;",
        )

        # Mention-only users still cannot chat with the bot.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> intrude", ts="32.3", user="UEXTRA")
            )
        )
        self.assertEqual(len(harnesses["agy"].calls), 2)

    def test_bot_turn_limit_pauses_once_and_resets_on_human_message(self):
        harnesses = {"agy": FakeHarness("agy", response="reply <@U0HERMES>")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=2,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        # Turns 1 and 2 succeed.
        bridge.on_event(
            mention_event("<@UBOT> one", ts="32.1", user="U0HERMES", bot_id="B0H")
        ).result(timeout=5)
        bridge.on_event(
            mention_event("<@UBOT> two", ts="32.2", thread_ts="32.1", user="U0HERMES", bot_id="B0H")
        ).result(timeout=5)
        self.assertEqual(len(harnesses["agy"].calls), 2)

        # Turn 3 hits the cap and posts one notice without mentioning the peer bot.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> three", ts="32.3", thread_ts="32.1", user="U0HERMES", bot_id="B0H")
            )
        )
        self.assertEqual(len(harnesses["agy"].calls), 2)
        self.assertIn("limit reached (2)", client.messages[-1]["text"])
        self.assertNotIn("<@U0HERMES>", client.messages[-1]["text"])
        count_after_notice = len(client.messages)

        # Turn 4 is silently ignored (no extra notice spam).
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> four", ts="32.4", thread_ts="32.1", user="U0HERMES", bot_id="B0H")
            )
        )
        self.assertEqual(len(client.messages), count_after_notice)

        # Human reply resets the counter; next bot turn runs as 1/2.
        bridge.on_event(
            mention_event("<@UBOT> continue", ts="32.5", thread_ts="32.1")
        ).result(timeout=5)
        bridge.on_event(
            mention_event("<@UBOT> again", ts="32.6", thread_ts="32.1", user="U0HERMES", bot_id="B0H")
        ).result(timeout=5)
        self.assertIn("bot turn 1/2", harnesses["agy"].calls[-1]["prompt"])

    def test_per_agent_allowed_bots_and_zero_max_turns(self):
        harnesses = {
            "agy": FakeHarness("agy", response="<@U0HERMES> <@U0OTHERBOT>"),
            "claude": FakeHarness("claude", response="claude reply"),
            "codex": FakeHarness("codex", response="codex reply"),
        }
        agents = {
            "agy": make_agent(self.tmp, "agy", "agy", allowed_bots=("U0HERMES", "U0NOENV")),
            "claude": make_agent(self.tmp, "claude", "claude", allowed_bots=()),
            "codex": make_agent(self.tmp, "codex", "codex"),
        }
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES", "U0OTHERBOT"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, default="agy", settings=settings
        )

        # agy allows U0HERMES (and only restores U0HERMES, not U0OTHERBOT).
        bridge.on_event(
            mention_event("<@UBOT> hi", ts="33.1", user="U0HERMES", bot_id="B0H")
        ).result(timeout=5)
        self.assertEqual(client.messages[-1]["text"], "<@U0HERMES> &lt;@U0OTHERBOT&gt;")

        # agy blocks U0OTHERBOT even though it is in ALLOWED_BOT_USER_IDS.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> hi", ts="33.2", user="U0OTHERBOT", bot_id="B0O")
            )
        )
        # Bot listed only in allowed_bots (not ALLOWED_BOT_USER_IDS) is rejected.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> hi", ts="33.3", user="U0NOENV", bot_id="B0N")
            )
        )
        # Bot cannot switch thread to claude (allowed_bots=[]); binding stays agy.
        self.assertIsNone(
            bridge.on_event(
                mention_event(
                    "<@UBOT> agent:claude steal",
                    ts="33.4",
                    thread_ts="33.1",
                    user="U0HERMES",
                    bot_id="B0H",
                )
            )
        )
        self.assertEqual(bridge.store.get_thread_agent("T1", "C1", "33.1"), "agy")
        self.assertEqual(harnesses["claude"].calls, [])

        # Empty bot mention and unknown directive are silently ignored without burning turns.
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT>", ts="33.5", thread_ts="33.1", user="U0HERMES", bot_id="B0H")
            )
        )
        self.assertIsNone(
            bridge.on_event(
                mention_event(
                    "<@UBOT> agent:nope hi",
                    ts="33.6",
                    thread_ts="33.1",
                    user="U0HERMES",
                    bot_id="B0H",
                )
            )
        )
        self.assertEqual(bridge.store.get_bot_turns("T1", "C1", "33.1"), 1)

        # codex inherits ALLOWED_BOT_USER_IDS, so U0OTHERBOT can chat with codex.
        bridge.on_event(
            mention_event("<@UBOT> agent:codex hi", ts="33.7", user="U0OTHERBOT", bot_id="B0O")
        ).result(timeout=5)
        self.assertEqual(len(harnesses["codex"].calls), 1)

        # MAX_BOT_TURNS=0 disables bot-to-bot replies silently.
        bridge.settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=0,
        )
        self.assertIsNone(
            bridge.on_event(
                mention_event("<@UBOT> hi", ts="33.8", user="U0HERMES", bot_id="B0H")
            )
        )
        self.assertEqual(len(harnesses["agy"].calls), 1)

    def test_bot_mid_message_mention_directive_routes_to_requested_agent(self):
        harnesses = {
            "claude": FakeHarness("claude", response="from claude"),
            "agy": FakeHarness("agy", response="from agy"),
        }
        agents = {name: make_agent(self.tmp, name, name) for name in harnesses}
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, default="claude", settings=settings
        )
        bridge.on_event(
            mention_event(
                "Done — removed reminder. <@UBOT> agent:agy — run the checks",
                ts="34.1",
                user="U0HERMES",
                bot_id="B0H",
            )
        ).result(timeout=5)
        self.assertEqual(harnesses["claude"].calls, [])
        self.assertEqual(len(harnesses["agy"].calls), 1)
        self.assertEqual(bridge.store.get_thread_agent("T1", "C1", "34.1"), "agy")
        self.assertIn(
            "Done — removed reminder. — run the checks",
            harnesses["agy"].calls[-1]["prompt"],
        )
        self.assertEqual(client.messages[-1]["text"], "from agy")

    def test_slack_format_note_content_and_peer_mention_exception(self):
        note = app._SLACK_FORMAT_NOTE
        self.assertTrue(note.endswith("\n\n"))
        self.assertNotIn("\n\n\n", note)
        for fragment in (
            "mrkdwn",
            "*single asterisks*",
            "_underscores_",
            "~tildes~",
            "`backticks`",
            "fenced code blocks",
            "**bold**",
            "headings",
            "tables",
            "images",
            "[label](url)",
            "bare",
            '"<", ">" and "&"',
            "<@USER_ID>",
            "peer bot",
            "concise",
        ):
            self.assertIn(fragment, note)
        self.assertNotIn("blockquote", note.lower())

    def test_slack_format_note_preserves_indentation_and_combines_with_notes(self):
        harnesses = {"agy": FakeHarness("agy", response="ok")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=10,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        # Indentation in a DM prompt is preserved verbatim after the note.
        indented = "    def f():\n        return 1\n    # end"
        bridge.on_event(dm_event(indented, ts="40.1"), is_dm=True).result(timeout=5)
        self.assertEqual(
            self._strip_format_note(harnesses["agy"].calls[-1]["prompt"]),
            indented,
        )

        # Bot turn + attachment yields format note, bot-turn note, user text, attachment note.
        bridge.on_event(
            mention_event(
                "<@UBOT> check this file",
                ts="40.2",
                user="U0HERMES",
                bot_id="B0HERMES",
                subtype="file_share",
                files=[{"id": "F1"}],
            )
        ).result(timeout=5)
        prompt = harnesses["agy"].calls[-1]["prompt"]
        self.assertNotIn("\n\n\n", prompt)
        self.assertEqual(prompt.count(app._SLACK_FORMAT_NOTE), 1)
        self.assertEqual(prompt.count(app._ATTACHMENT_NOTE), 1)
        body = self._strip_format_note(prompt)
        self.assertTrue(
            body.startswith("[Bridge note: this message is from peer bot <@U0HERMES>")
        )
        self.assertIn("bot turn 1/10", body)
        self.assertIn("check this file", body)
        self.assertTrue(body.endswith(app._ATTACHMENT_NOTE))
        bot_note_idx = prompt.index("peer bot <@U0HERMES>")
        user_idx = prompt.index("check this file")
        attach_idx = prompt.index(app._ATTACHMENT_NOTE)
        self.assertLess(0, bot_note_idx)
        self.assertLess(bot_note_idx, user_idx)
        self.assertLess(user_idx, attach_idx)

    def test_format_note_absent_from_help_error_and_bot_limit_notices(self):
        harnesses = {"agy": FakeHarness("agy", response="ok")}
        agents = {"agy": make_agent(self.tmp, "agy", "agy")}
        settings = make_settings(
            self.tmp,
            allowed_bot_user_ids=frozenset({"U0HERMES"}),
            max_bot_turns=1,
        )
        bridge, client, _ = self._bridge(
            harnesses=harnesses, agents=agents, settings=settings
        )

        self.assertIsNone(bridge.on_event(mention_event("<@UBOT>", ts="41.1")))
        self.assertIsNone(
            bridge.on_event(mention_event("<@UBOT> agent:missing hi", ts="41.2"))
        )
        self.assertIsNone(
            bridge.on_event(
                dm_event("", ts="41.3", subtype="file_share", files=[{"id": "F1"}]),
                is_dm=True,
            )
        )
        self.assertEqual(harnesses["agy"].calls, [])

        # First bot turn runs with the note; second hits the limit without running.
        bridge.on_event(
            mention_event("<@UBOT> first", ts="41.4", user="U0HERMES", bot_id="B0H")
        ).result(timeout=5)
        self.assertIsNone(
            bridge.on_event(
                mention_event(
                    "<@UBOT> second",
                    ts="41.5",
                    thread_ts="41.4",
                    user="U0HERMES",
                    bot_id="B0H",
                )
            )
        )
        self.assertEqual(len(harnesses["agy"].calls), 1)
        self.assertIn("turn limit reached", client.messages[-1]["text"])
        for msg in client.messages:
            self.assertNotIn("mrkdwn", msg["text"])
            self.assertNotIn(app._SLACK_FORMAT_NOTE, msg["text"])


class HandlerRegistrationTests(unittest.TestCase):
    def test_registers_both_events_and_guards_dms(self):
        class FakeApp:
            def __init__(self):
                self.handlers = {}

            def event(self, name):
                def decorator(fn):
                    self.handlers[name] = fn
                    return fn

                return decorator

        fake_app = FakeApp()
        bridge = mock.Mock()
        app.register_slack_handlers(fake_app, bridge)
        self.assertEqual(set(fake_app.handlers), {"app_mention", "message"})

        app_mention = {"type": "app_mention", "user": "U1", "channel": "C1", "ts": "1.1", "text": "hi"}
        fake_app.handlers["app_mention"](app_mention, {"team_id": "T1"})
        bridge.on_event.assert_called_once_with(app_mention, body={"team_id": "T1"}, is_dm=False)

        bridge.on_event.reset_mock()
        dm = dm_event("hello")
        fake_app.handlers["message"](dm, {"team_id": "T1"})
        bridge.on_event.assert_called_once_with(dm, body={"team_id": "T1"}, is_dm=True)

        bridge.on_event.reset_mock()
        channel_message = mention_event("hi", channel="C1", channel_type="channel")
        fake_app.handlers["message"](channel_message, {"team_id": "T1"})
        bridge.on_event.assert_not_called()


class ManifestTests(unittest.TestCase):
    def test_manifest_has_socket_mode_scopes_and_events(self):
        manifest_path = Path(__file__).resolve().parents[1] / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertTrue(manifest["settings"]["socket_mode_enabled"])
        self.assertTrue(manifest["settings"]["interactivity"]["is_enabled"])
        scopes = set(manifest["oauth_config"]["scopes"]["bot"])
        self.assertTrue(
            {
                "app_mentions:read",
                "assistant:write",
                "chat:write",
                "im:history",
                "im:read",
                "im:write",
                "reactions:write",
            }.issubset(scopes)
        )
        events = set(manifest["settings"]["event_subscriptions"]["bot_events"])
        self.assertEqual(events, {"app_mention", "message.im"})
        self.assertNotIn("request_url", manifest["settings"]["event_subscriptions"])
        self.assertEqual(manifest["features"]["bot_user"]["display_name"], "Agent Bridge")
        # Messages tab must be enabled or Slack disables DMs to the app.
        app_home = manifest["features"]["app_home"]
        self.assertTrue(app_home["messages_tab_enabled"])
        self.assertFalse(app_home["messages_tab_read_only_enabled"])


if __name__ == "__main__":
    unittest.main()
