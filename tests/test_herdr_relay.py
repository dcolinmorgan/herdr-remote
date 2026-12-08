import ast
import asyncio
import base64
import importlib.util
import json
import logging
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest import mock
import urllib.parse
import uuid


RELAY_PATH = Path(__file__).resolve().parents[1] / "relay" / "herdr_relay.py"


class _ConnectionClosed(Exception):
    pass


def _websockets_stubs():
    websockets = types.ModuleType("websockets")
    websockets.__path__ = []
    websockets_asyncio = types.ModuleType("websockets.asyncio")
    websockets_asyncio.__path__ = []
    websockets_server = types.ModuleType("websockets.asyncio.server")
    websockets_server.serve = object()
    exceptions = types.ModuleType("websockets.exceptions")
    exceptions.ConnectionClosedError = _ConnectionClosed
    exceptions.ConnectionClosedOK = _ConnectionClosed
    return {
        "websockets": websockets,
        "websockets.asyncio": websockets_asyncio,
        "websockets.asyncio.server": websockets_server,
        "websockets.exceptions": exceptions,
    }


def _http_stubs():
    """The two websockets modules process_request imports at call time, not at load time.

    loaded_relay's stub package has no submodules, so a test that drives the HTTP push endpoint
    has to supply these itself -- only the status code and the body matter to the callers here.
    """
    http11 = types.ModuleType("websockets.http11")

    class Response:
        def __init__(self, status_code, reason_phrase, headers, body):
            self.status_code = status_code
            self.reason_phrase = reason_phrase
            self.headers = headers
            self.body = body

    http11.Response = Response
    datastructures = types.ModuleType("websockets.datastructures")

    class Headers(list):
        pass

    datastructures.Headers = Headers
    return {"websockets.http11": http11, "websockets.datastructures": datastructures}


@contextmanager
def loaded_relay(*, herdr_bin=None, relay_host=None, relay_token=None, trusted_origins=None,
                 shell_panes=None):
    module_name = f"herdr_relay_test_{uuid.uuid4().hex}"
    logger = logging.getLogger("herdr-relay")
    original_handlers = tuple(logger.handlers)
    original_level = logger.level
    audit_logger = logging.getLogger("herdr-audit")
    original_audit_handlers = tuple(audit_logger.handlers)
    original_audit_level = audit_logger.level
    original_audit_disabled = audit_logger.disabled
    original_disabled = logger.disabled
    websockets_logger = logging.getLogger("websockets")
    original_websockets_level = websockets_logger.level

    with tempfile.TemporaryDirectory() as log_dir:
        environment = {"HERDR_LOG_DIR": log_dir}
        if herdr_bin is not None:
            environment["HERDR_BIN"] = herdr_bin
        if relay_host is not None:
            environment["HERDR_RELAY_HOST"] = relay_host
        if relay_token is not None:
            environment["HERDR_RELAY_TOKEN"] = relay_token
        if trusted_origins is not None:
            environment["HERDR_TRUSTED_ORIGINS"] = trusted_origins
        if shell_panes is not None:
            environment["HERDR_SHELL_PANES"] = shell_panes

        with mock.patch.dict(os.environ, environment, clear=False), mock.patch.dict(
            sys.modules, _websockets_stubs(), clear=False
        ):
            for name, value in (
                ("HERDR_BIN", herdr_bin),
                ("HERDR_RELAY_HOST", relay_host),
                ("HERDR_RELAY_TOKEN", relay_token),
                ("HERDR_TRUSTED_ORIGINS", trusted_origins),
                ("HERDR_SHELL_PANES", shell_panes),
            ):
                if value is None:
                    os.environ.pop(name, None)

            spec = importlib.util.spec_from_file_location(module_name, RELAY_PATH)
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
                logger.disabled = True
                yield module
            finally:
                sys.modules.pop(module_name, None)
                for handler in tuple(logger.handlers):
                    if handler not in original_handlers:
                        logger.removeHandler(handler)
                        handler.close()
                logger.setLevel(original_level)
                for handler in tuple(audit_logger.handlers):
                    if handler not in original_audit_handlers:
                        audit_logger.removeHandler(handler)
                        handler.close()
                audit_logger.setLevel(original_audit_level)
                audit_logger.disabled = original_audit_disabled
                logger.disabled = original_disabled
                websockets_logger.setLevel(original_websockets_level)


class _FakeWebSocket:
    def __init__(self, messages, headers=None):
        self.remote_address = ("127.0.0.1", 12345)
        self.request = types.SimpleNamespace(
            headers={
                "User-Agent": "Python unittest",
                "Origin": "",
                **(headers or {}),
            }
        )
        self._messages = iter(messages)
        self.sent = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration:
            raise StopAsyncIteration

    async def send(self, message):
        self.sent.append(message)


class RelayConfigurationTests(unittest.TestCase):
    def test_relay_defaults_to_loopback(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.RELAY_HOST, "127.0.0.1")

    def test_herdr_defaults_to_path_lookup(self):
        with loaded_relay() as relay:
            expected = relay.shutil.which("herdr")
            if expected is None:
                expected = "herdr" if relay.sys.platform == "win32" else "/opt/homebrew/bin/herdr"
            self.assertEqual(relay.HERDR, expected)

    def test_herdr_bin_override_is_honored(self):
        configured_path = os.path.join("custom", "bin", "herdr")
        with loaded_relay(herdr_bin=configured_path) as relay:
            self.assertEqual(relay.HERDR, configured_path)

    def test_herdr_output_uses_utf8_decoding(self):
        with loaded_relay() as relay:
            completed = subprocess.CompletedProcess([], 0, stdout="ready\n", stderr="")
            with mock.patch.object(relay.subprocess, "run", return_value=completed) as run:
                for remote in (None, "agent-host"):
                    with self.subTest(remote=remote):
                        self.assertEqual(relay.run_herdr("pane", "list", remote=remote), "ready")
                        kwargs = run.call_args.kwargs
                        self.assertEqual(kwargs["encoding"], "utf-8")
                        self.assertEqual(kwargs["errors"], "replace")

    def test_herdr_output_falls_back_to_empty_string_on_invocation_error(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay.subprocess, "run", side_effect=OSError("unavailable")):
                self.assertEqual(relay.run_herdr("pane", "list"), "")


class RelayPaneStateTests(unittest.TestCase):
    def test_stale_panes_are_removed_from_agent_cache(self):
        with loaded_relay() as relay:
            relay.known_panes.update({"active-pane", "stale-pane"})
            relay.agent_cache.update({
                "active-pane": {"pane_id": "active-pane", "project": "current"},
                "stale-pane": {"pane_id": "stale-pane", "project": "old"},
            })

            relay.update_pane_maps([
                {"pane_id": "active-pane", "remote": None},
            ])

            # Stale panes are dropped; surviving entries are refreshed from the
            # poll rather than keeping whatever was cached previously.
            self.assertNotIn("stale-pane", relay.agent_cache)
            self.assertNotIn("stale-pane", relay.known_panes)
            self.assertEqual(list(relay.agent_cache), ["active-pane"])
            # `project: current` is gone -- the point of the assertion. The two activity stamps are
            # added by the same call (stamp_activity) and are asserted where they belong.
            cached = dict(relay.agent_cache["active-pane"])
            for stamp in ("last_active_at", "last_seen_at"):
                cached.pop(stamp, None)
            self.assertEqual(cached, {"pane_id": "active-pane", "remote": None})


class _Clock:
    """A hand-cranked wall clock. The ledger's whole meaning is `active_at > seen_at`, so a test of
    it that races the real clock would be a test of the clock's resolution."""

    def __init__(self, start=1_700_000_000.0):
        self.now = start

    def time(self):
        return self.now

    def tick(self, seconds=1.0):
        self.now += seconds
        return self.now


@contextmanager
def frozen_clock(relay, start=1_700_000_000.0):
    clock = _Clock(start)
    stub = types.SimpleNamespace(time=clock.time, monotonic=time.monotonic, sleep=time.sleep)
    with mock.patch.object(relay, "time", stub):
        yield clock


def relay_seen_on():
    with loaded_relay() as relay:
        return relay.SEEN_ON


def _pane(pane_id, host="local", **extra):
    return {"pane_id": pane_id, "host": host, "remote": None if host == "local" else host, **extra}


class RelayActivityLedgerTests(unittest.TestCase):
    """The two timestamps a client needs to say "this finished while you weren't looking".

    herdr reports neither, so the relay owns both, and every rule here is one that decides whether
    a phone opens on a useful column or on a screen of false alerts.
    """

    def test_a_pane_starts_out_seen(self):
        """A first sighting seeds active_at == seen_at, so nothing is unread on a fresh relay. The
        alternative is that every client's first connection is a wall of alerts for work it has
        already looked at at the desk."""
        with loaded_relay() as relay, frozen_clock(relay):
            relay.update_pane_maps([_pane("w1:p1", status="done")], [])
            entry = relay.pane_activity[("local", "w1:p1")]
            self.assertEqual(entry["active_at"], entry["seen_at"])

    def test_a_pane_first_seen_as_done_is_not_unread(self):
        """The same rule stated the way it will be read: only transitions observed AFTER the relay
        first saw a pane may mark it unread -- which is what the blocked-push path already does by
        never firing on a first sighting."""
        with loaded_relay() as relay, frozen_clock(relay) as clock:
            agents = [_pane("w1:p1", status="done")]
            relay.update_pane_maps(agents, [])
            clock.tick(60)
            relay.update_pane_maps([_pane("w1:p1", status="done")], [])
            entry = relay.pane_activity[("local", "w1:p1")]
            self.assertEqual(entry["active_at"], entry["seen_at"],
                             "a pane that never moved was marked unread")

    def test_a_status_change_is_the_only_thing_that_marks_a_pane_unread(self):
        with loaded_relay() as relay, frozen_clock(relay) as clock:
            relay.update_pane_maps([_pane("w1:p1", status="working")], [])
            clock.tick(30)
            relay.update_pane_maps([_pane("w1:p1", status="done")], [])
            entry = relay.pane_activity[("local", "w1:p1")]
            self.assertGreater(entry["active_at"], entry["seen_at"])

    def test_looking_at_a_pane_clears_it(self):
        """seen_at = now, and the row leaves the section on its own -- nothing to mark read."""
        with loaded_relay() as relay, frozen_clock(relay) as clock:
            relay.update_pane_maps([_pane("w1:p1", status="working")], [])
            clock.tick(30)
            relay.update_pane_maps([_pane("w1:p1", status="done")], [])
            clock.tick(5)
            relay.activity_note_seen("w1:p1")
            entry = relay.pane_activity[("local", "w1:p1")]
            self.assertGreater(entry["seen_at"], entry["active_at"])

    def test_only_the_messages_that_mean_you_looked_clear_it(self):
        """`focus` moves herdr's own cursor at the desk without the client reading anything, and the
        tab/workspace verbs name no pane at all."""
        self.assertLessEqual(
            {"read_pane", "get_history", "respond", "send_keys", "send_text", "agent_prompt"},
            set(relay_seen_on()))
        for absent in ("focus", "create_tab", "rename_tab", "close_tab", "rename_agent",
                       "push_subscribe", "push_unsubscribe", "agents"):
            self.assertNotIn(absent, relay_seen_on())

    def test_an_unknown_pane_cannot_grow_the_ledger(self):
        """Otherwise a client naming bogus ids writes one durable entry per id."""
        with loaded_relay() as relay, frozen_clock(relay):
            relay.activity_note_seen("nobody:p9")
            self.assertEqual(relay.pane_activity, {})

    def test_a_gone_pane_is_forgotten_so_a_reused_id_starts_clean(self):
        with loaded_relay() as relay, frozen_clock(relay) as clock:
            relay.update_pane_maps([_pane("w1:p1", status="working")], [_pane("w1:p2")])
            clock.tick(30)
            relay.update_pane_maps([_pane("w1:p1", status="working")], [_pane("w1:p3")])
            self.assertNotIn(("local", "w1:p2"), relay.pane_activity,
                             "a closed pane kept its history for the next pane to inherit")
            self.assertIn(("local", "w1:p3"), relay.pane_activity)

    def test_shell_panes_are_in_the_ledger_too(self):
        """The reason this hangs off the pane sweep rather than a status-transition listener: a
        removal event derived from an agent status map never fires for a pane with no agent."""
        with loaded_relay() as relay, frozen_clock(relay):
            relay.update_pane_maps([], [_pane("w1:p2"), _pane("w1:p5")])
            self.assertEqual(sorted(k[1] for k in relay.pane_activity), ["w1:p2", "w1:p5"])

    def test_the_same_pane_id_on_two_hosts_is_two_panes(self):
        """Every herdr numbers its own panes, and this is the one map that reaches disk -- where a
        collision would stick."""
        with loaded_relay() as relay, frozen_clock(relay) as clock:
            relay.update_pane_maps(
                [_pane("w1:p1", status="working"), _pane("w1:p1", host="gpu", status="working")], [])
            clock.tick(30)
            relay.update_pane_maps(
                [_pane("w1:p1", status="done"), _pane("w1:p1", host="gpu", status="working")], [])
            local = relay.pane_activity[("local", "w1:p1")]
            gpu = relay.pane_activity[("gpu", "w1:p1")]
            self.assertGreater(local["active_at"], local["seen_at"])
            self.assertEqual(gpu["active_at"], gpu["seen_at"],
                             "a transition on one host marked the other host's pane unread")

    def test_the_stamps_go_out_in_milliseconds(self):
        """Every client that will compare them is JavaScript; it should not have to know which unit
        this relay thinks in."""
        with loaded_relay() as relay, frozen_clock(relay, start=1_700_000_000.5):
            agents = [_pane("w1:p1", status="idle")]
            shells = [_pane("w1:p2")]
            relay.update_pane_maps(agents, shells)
            for record in (agents[0], shells[0]):
                self.assertEqual(record["last_active_at"], 1_700_000_000_500)
                self.assertEqual(record["last_seen_at"], 1_700_000_000_500)

    def test_a_pane_with_no_entry_carries_neither_stamp(self):
        """Both absent must read as "nothing known", which is how a client older than this file --
        and this relay before it -- keeps working."""
        with loaded_relay() as relay:
            records = [_pane("w9:p9")]
            relay.stamp_activity(records)
            self.assertNotIn("last_active_at", records[0])
            self.assertNotIn("last_seen_at", records[0])


class RelayActivityPersistenceTests(unittest.TestCase):
    def test_a_write_survives_a_reload(self):
        with loaded_relay() as relay, frozen_clock(relay, start=1_700_000_000.0):
            relay.update_pane_maps([_pane("w1:p1", status="idle")], [])
            relay._write_activity()
            relay.pane_activity = {}
            relay._load_activity()
            self.assertEqual(relay.pane_activity,
                             {("local", "w1:p1"): {"active_at": 1_700_000_000.0,
                                                   "seen_at": 1_700_000_000.0}})

    def test_the_write_is_atomic(self):
        """A crash mid-write must not leave a half file that then fails to parse and silently costs
        everyone's unread column."""
        with loaded_relay() as relay, frozen_clock(relay):
            relay.update_pane_maps([_pane("w1:p1", status="idle")], [])
            relay._write_activity()
            self.assertTrue(os.path.isfile(relay.ACTIVITY_FILE))
            self.assertFalse(os.path.isfile(relay.ACTIVITY_FILE + ".tmp"),
                             "the temp file was left behind, so the rename did not happen")

    def test_load_drops_what_it_cannot_trust(self):
        """This file outlives the process that wrote it: a shape change, a truncated write or a
        hand-edit costs the unread column, not the relay's startup. `True` is an int in python and
        as a timestamp would sort a pane unread forever."""
        with loaded_relay() as relay, frozen_clock(relay, start=1_700_000_000.0):
            with open(relay.ACTIVITY_FILE, "w") as f:
                json.dump({
                    "local": {
                        "good": {"active_at": 1_699_999_999.0, "seen_at": 1_699_999_999.0},
                        "bool": {"active_at": True, "seen_at": True},
                        "text": {"active_at": "now", "seen_at": 1.0},
                        "half": {"active_at": 1.0},
                        "notdict": 5,
                        "ancient": {"active_at": 1.0, "seen_at": 1.0},
                    },
                    "notdict": 7,
                }, f)
            relay.pane_activity = {}
            relay._load_activity()
            self.assertEqual(list(relay.pane_activity), [("local", "good")])

    def test_an_unreadable_file_is_not_fatal(self):
        with loaded_relay() as relay:
            with open(relay.ACTIVITY_FILE, "w") as f:
                f.write("{ this is not json")
            relay.pane_activity = {"sentinel": 1}
            relay._load_activity()
            self.assertEqual(relay.pane_activity, {"sentinel": 1},
                             "a corrupt ledger replaced the in-memory one")

    def test_writes_are_debounced(self):
        """An open pane's mirror tick marks it seen every 3s. In memory that is free; on disk it
        would be one write per tick, forever."""
        async def scenario():
            with loaded_relay() as relay, frozen_clock(relay):
                writes = []
                with mock.patch.object(relay, "_write_activity", side_effect=lambda: writes.append(1)):
                    relay.update_pane_maps([_pane("w1:p1", status="idle")], [])
                    for _ in range(20):
                        relay.activity_note_seen("w1:p1")
                    await asyncio.sleep(0)
                    self.assertEqual(writes, [], "the ledger wrote before the debounce elapsed")
                    self.assertIsNotNone(relay._activity_flush_task)
                    await relay.flush_activity()
                    self.assertEqual(writes, [1], "21 changes cost more than one write")
                    relay._activity_flush_task.cancel()
        asyncio.run(scenario())

    def test_flush_with_nothing_pending_writes_nothing(self):
        async def scenario():
            with loaded_relay() as relay:
                with mock.patch.object(relay, "_write_activity") as write:
                    await relay.flush_activity()
                    write.assert_not_called()
        asyncio.run(scenario())

    @staticmethod
    def _pane_list(label=None):
        pane = {
            "pane_id": "w1:p1",
            "agent": "claude",
            "agent_status": "idle",
            "cwd": "/home/user/personal",
            "workspace_id": "w1",
            "tab_id": "w1:t1",
        }
        if label is not None:
            pane["label"] = label
        return json.dumps({"result": {"panes": [pane]}})

    @staticmethod
    def _workspace_list(label="central AC"):
        return json.dumps({
            "result": {"workspaces": [{"workspace_id": "w1", "label": label}]}
        })

    @staticmethod
    def _agent_list(name=None):
        agents = [] if name is None else [{"pane_id": "w1:p1", "name": name}]
        return json.dumps({"result": {"agents": agents}})

    def test_workspace_name_is_exposed_to_clients(self):
        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[self._pane_list(), self._workspace_list(), self._agent_list()],
            ):
                agents = relay.get_agents_from_host()

            # Without this, clients fall back to the cwd basename ("personal").
            self.assertEqual(agents[0]["workspace_label"], "central AC")

    def test_workspace_name_does_not_overwrite_the_pane_label(self):
        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[self._pane_list(label="pane name"), self._workspace_list(),
                             self._agent_list()],
            ):
                agents = relay.get_agents_from_host()

            # Tab chips key off label, so it must stay pane-scoped.
            self.assertEqual(agents[0]["label"], "pane name")
            self.assertEqual(agents[0]["workspace_label"], "central AC")

    def test_pane_label_stays_empty_when_herdr_gives_none(self):
        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[self._pane_list(), self._workspace_list(), self._agent_list()],
            ):
                agents = relay.get_agents_from_host()

            self.assertEqual(agents[0]["label"], "")

    def test_the_agent_name_becomes_the_label(self):
        """The name herdr knows the agent by is what every client renders.

        `pane list` carries the pane's label and never the agent's name, and nothing sets a pane
        label by default -- so without this lookup an agent started as `mfc-exec` reaches the
        clients with an empty label and is drawn as its pane id.
        """
        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[self._pane_list(), self._workspace_list(),
                             self._agent_list("mfc-exec")],
            ):
                agents = relay.get_agents_from_host()

            self.assertEqual(agents[0]["label"], "mfc-exec")

    def test_the_agent_name_wins_over_a_pane_label(self):
        """Both can be set; the name is the one the operator addresses the agent by, and the one
        `herdr agent rename` writes."""
        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[self._pane_list(label="pane name"), self._workspace_list(),
                             self._agent_list("mfc-exec")],
            ):
                agents = relay.get_agents_from_host()

            self.assertEqual(agents[0]["label"], "mfc-exec")

    def test_unusable_agent_list_falls_back_to_the_pane_label(self):
        """A broken `agent list` must not cost the clients the label they had before."""
        for raw in ("", "not json", json.dumps({"result": {}})):
            with self.subTest(raw=raw):
                with loaded_relay() as relay:
                    with mock.patch.object(
                        relay,
                        "run_herdr",
                        side_effect=[self._pane_list(label="pane name"),
                                     self._workspace_list(), raw],
                    ):
                        agents = relay.get_agents_from_host()

                    self.assertEqual(agents[0]["label"], "pane name")

    def test_unusable_workspace_list_leaves_workspace_label_empty(self):
        for raw in ("", "not json", json.dumps({"result": {}})):
            with self.subTest(raw=raw):
                with loaded_relay() as relay:
                    with mock.patch.object(
                        relay,
                        "run_herdr",
                        side_effect=[self._pane_list(), raw, self._agent_list()],
                    ):
                        agents = relay.get_agents_from_host()

                    self.assertEqual(agents[0]["workspace_label"], "")
                    self.assertEqual(agents[0]["project"], "personal")

    def test_unusable_pane_list_skips_the_workspace_lookup(self):
        with loaded_relay() as relay:
            calls = []

            def record(*args, **kwargs):
                calls.append(args)
                return "not json"

            with mock.patch.object(relay, "run_herdr", side_effect=record):
                self.assertEqual(relay.get_agents_from_host(), [])

            # An unreachable SSH remote should not cost a second timeout.
            self.assertEqual(calls, [("pane", "list")])


class RelaySessionSwitchTests(unittest.TestCase):
    SESSION_LIST = (
        "name                 status   directory                socket\n"
        "default              stopped  /home/u/.config/herdr    /home/u/.config/herdr/herdr.sock\n"
        "personal             running  /home/u/.config/herdr/s  /home/u/.config/herdr/s/herdr.sock\n"
    )

    def test_get_sessions_parses_name_and_running_state(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=self.SESSION_LIST):
                sessions = relay.get_sessions()

            self.assertEqual(
                sessions,
                [{"name": "default", "running": False},
                 {"name": "personal", "running": True}],
            )

    def test_get_sessions_forwards_remote_to_run_herdr(self):
        # The one unpinned hop: a regression that dropped `remote=` here
        # would validate a *remote* switch against *local* session names --
        # a validation bypass. Not caught by shape alone; pin the call arg.
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=self.SESSION_LIST) as run_herdr:
                relay.get_sessions(remote="user@host")

            run_herdr.assert_called_once_with("session", "list", remote="user@host")

    def test_get_sessions_caches_within_ttl(self):
        # sessions_message() calls this once per source on every client
        # connect, each a blocking subprocess; a second call within the TTL
        # must not pay for another one.
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=self.SESSION_LIST) as run_herdr:
                first = relay.get_sessions(remote="user@host")
                second = relay.get_sessions(remote="user@host")

            self.assertEqual(first, second)
            run_herdr.assert_called_once_with("session", "list", remote="user@host")

    def test_reset_pane_state_clears_session_list_cache(self):
        # A real switch must always validate and display against a freshly
        # read session list, never a pre-switch one still inside its TTL.
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=self.SESSION_LIST) as run_herdr:
                relay.get_sessions(remote="user@host")
                relay.reset_pane_state()
                relay.get_sessions(remote="user@host")

            self.assertEqual(run_herdr.call_count, 2)

    def test_get_sessions_returns_empty_on_unusable_output(self):
        for raw in ("", "   ", "name status\n", "garbage"):
            with self.subTest(raw=raw):
                with loaded_relay() as relay:
                    with mock.patch.object(relay, "run_herdr", return_value=raw):
                        self.assertEqual(relay.get_sessions(), [])

    def test_herdr_env_sets_session_when_active(self):
        with loaded_relay() as relay:
            env = relay._herdr_env("personal")
            self.assertEqual(env["HERDR_SESSION"], "personal")

    def test_herdr_env_strips_inherited_session_for_default(self):
        # The relay's own env pins a session via config.env. Following herdr's
        # default session means removing it, not inheriting it.
        with loaded_relay() as relay:
            with mock.patch.dict(
                relay.os.environ,
                {"HERDR_SESSION": "personal", "HERDR_SOCKET_PATH": "/tmp/x.sock"},
            ):
                env = relay._herdr_env(None)

            self.assertNotIn("HERDR_SESSION", env)
            self.assertNotIn("HERDR_SOCKET_PATH", env)

    def test_active_session_falls_back_to_env_default_for_local(self):
        with loaded_relay() as relay:
            relay.ACTIVE_SESSIONS.clear()
            relay.DEFAULT_LOCAL_SESSION = "personal"

            self.assertEqual(relay.active_session_for(None), "personal")
            # A remote has no env default; it follows its own default session.
            self.assertIsNone(relay.active_session_for("user@host"))

    def test_active_session_prefers_explicit_selection(self):
        with loaded_relay() as relay:
            relay.DEFAULT_LOCAL_SESSION = "personal"
            relay.ACTIVE_SESSIONS[None] = "default"

            self.assertEqual(relay.active_session_for(None), "default")

    def test_explicit_none_overrides_env_default(self):
        # Selecting "herdr's default session" must not fall back to the env.
        with loaded_relay() as relay:
            relay.DEFAULT_LOCAL_SESSION = "personal"
            relay.ACTIVE_SESSIONS[None] = None

            self.assertIsNone(relay.active_session_for(None))

    def test_remote_invocation_prefixes_session_assignment(self):
        with loaded_relay() as relay:
            relay.ACTIVE_SESSIONS["user@host"] = "personal"
            captured = {}

            def fake_run(cmd, **kwargs):
                captured["cmd"] = cmd
                captured["kwargs"] = kwargs
                return types.SimpleNamespace(stdout="", returncode=0)

            with mock.patch.object(relay.subprocess, "run", side_effect=fake_run):
                relay._invoke_herdr("pane", "list", remote="user@host")

            self.assertIn("HERDR_SESSION=personal", captured["cmd"])
            # The assignment must precede the binary in the remote argv.
            self.assertLess(
                captured["cmd"].index("HERDR_SESSION=personal"),
                captured["cmd"].index(relay.REMOTE_HERDR),
            )
            # An env= kwarg would not survive ssh; the remote session
            # assignment must travel via argv only, never the child env.
            self.assertNotIn("env", captured["kwargs"])

    def test_active_sessions_round_trip_through_state_file(self):
        with loaded_relay() as relay:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "active_sessions.json")
                with mock.patch.object(relay, "ACTIVE_SESSIONS_FILE", path):
                    relay.ACTIVE_SESSIONS.clear()
                    relay.ACTIVE_SESSIONS[None] = "default"
                    relay.ACTIVE_SESSIONS["user@host"] = "personal"
                    relay._save_active_sessions()

                    # JSON has no null keys, so local is stored as "local".
                    with open(path) as f:
                        self.assertEqual(
                            json.load(f), {"local": "default", "user@host": "personal"}
                        )

                    relay.ACTIVE_SESSIONS.clear()
                    relay._load_active_sessions()
                    self.assertEqual(
                        relay.ACTIVE_SESSIONS,
                        {None: "default", "user@host": "personal"},
                    )

    def test_load_active_sessions_ignores_non_string_values(self):
        # {"local": 5} parses and is a dict, but 5 would flow into
        # _herdr_env and make subprocess.run(env=...) raise TypeError,
        # which run_herdr swallows -- silently zeroing the agent list
        # forever, surviving every restart. The valid sibling entry must
        # still load: this isn't a whole-file reject, just a per-value one.
        with loaded_relay() as relay:
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, "active_sessions.json")
                with open(path, "w") as f:
                    json.dump({"local": 5, "user@host": "personal"}, f)
                with mock.patch.object(relay, "ACTIVE_SESSIONS_FILE", path):
                    relay.ACTIVE_SESSIONS.clear()
                    relay._load_active_sessions()
                    self.assertEqual(relay.ACTIVE_SESSIONS, {"user@host": "personal"})

    def test_load_active_sessions_tolerates_missing_and_corrupt_file(self):
        for content in (None, "not json", "[1,2,3]"):
            with self.subTest(content=content):
                with loaded_relay() as relay:
                    with tempfile.TemporaryDirectory() as tmp:
                        path = os.path.join(tmp, "active_sessions.json")
                        if content is not None:
                            with open(path, "w") as f:
                                f.write(content)
                        with mock.patch.object(relay, "ACTIVE_SESSIONS_FILE", path):
                            relay.ACTIVE_SESSIONS.clear()
                            relay._load_active_sessions()
                            self.assertEqual(relay.ACTIVE_SESSIONS, {})

    def test_reset_pane_state_clears_only_pane_keyed_state(self):
        with loaded_relay() as relay:
            relay.known_panes.add("w1:p1")
            relay.agent_cache["w1:p1"] = {"pane_id": "w1:p1"}
            relay.pane_remote_map["w1:p1"] = None
            relay.last_statuses["w1:p1"] = "working"
            relay.last_blocked_prompts["w1:p1"] = ("pid", (), "prompt?")
            relay.clients.add("sentinel-client")
            relay.push_subscriptions.append({"endpoint": "x"})
            before = relay.POLL_GENERATION

            relay.reset_pane_state()

            self.assertEqual(relay.known_panes, set())
            self.assertEqual(relay.agent_cache, {})
            self.assertEqual(relay.pane_remote_map, {})
            self.assertEqual(relay.last_statuses, {})
            self.assertEqual(relay.last_blocked_prompts, {})
            # Not pane-keyed; must survive a switch.
            self.assertIn("sentinel-client", relay.clients)
            self.assertEqual(len(relay.push_subscriptions), 1)
            self.assertEqual(relay.POLL_GENERATION, before + 1)

    def test_switch_does_not_leak_blocked_prompt_across_sessions(self):
        # w1:p1 exists in every session. update_pane_maps only prunes panes
        # absent from the new list, so without an explicit reset the old
        # fingerprint survives and suppresses a real notification.
        with loaded_relay() as relay:
            fingerprint = ("prompt-1", (), "Deploy to prod?")
            relay.known_panes.add("w1:p1")
            relay.last_blocked_prompts["w1:p1"] = fingerprint

            relay.update_pane_maps([{"pane_id": "w1:p1", "remote": None}])
            self.assertEqual(relay.last_blocked_prompts.get("w1:p1"), fingerprint)

            relay.reset_pane_state()
            self.assertIsNone(relay.last_blocked_prompts.get("w1:p1"))

    def test_stale_poll_bails_without_mutating_state(self):
        with loaded_relay() as relay:
            agents = [{"pane_id": "w1:p1", "agent": "claude", "status": "idle",
                       "cwd": "/tmp/x", "project": "x", "host": "local",
                       "remote": None, "label": "", "workspace_label": "",
                       "workspace_id": "w1", "tab_id": "w1:t1"}]

            async def switch_mid_broadcast(_message):
                relay.reset_pane_state()          # simulates a switch landing

            with mock.patch.object(relay, "get_all_panes", return_value=(agents, [])), \
                 mock.patch.object(relay, "broadcast", side_effect=switch_mid_broadcast):
                asyncio.run(relay._poll_once())

            # The poll must not repopulate state cleared by the switch.
            self.assertEqual(relay.last_statuses, {})

    def test_stale_poll_bails_after_blocked_broadcast_without_leaking_second_pane(self):
        # Two blocked panes: the first pane's broadcast is where the switch
        # lands. Without the post-broadcast/post-push generation check, the
        # loop would carry on to the second pane and re-seed its fingerprint.
        with loaded_relay() as relay:
            agents = [
                {"pane_id": "w1:p1", "agent": "claude", "status": "blocked",
                 "cwd": "/tmp/x", "project": "x", "host": "local", "remote": None},
                {"pane_id": "w1:p2", "agent": "claude", "status": "blocked",
                 "cwd": "/tmp/y", "project": "y", "host": "local", "remote": None},
            ]
            calls = {"blocked_broadcasts": 0}

            async def switch_on_first_blocked_broadcast(message):
                if message.get("type") == "agents":
                    return
                calls["blocked_broadcasts"] += 1
                if calls["blocked_broadcasts"] == 1:
                    relay.reset_pane_state()          # simulates a switch landing

            with mock.patch.object(relay, "get_all_panes", return_value=(agents, [])), \
                 mock.patch.object(relay, "read_pane", return_value="Deploy to prod?"), \
                 mock.patch.object(relay, "broadcast", side_effect=switch_on_first_blocked_broadcast), \
                 mock.patch.object(relay, "send_web_push", new=mock.AsyncMock()):
                asyncio.run(relay._poll_once())

            # The switch must stop the poll before it re-seeds a second pane.
            self.assertEqual(relay.last_blocked_prompts, {})

    def test_leaving_blocked_sends_no_push(self):
        # A subscription is taken out with userVisibleOnly: true, which is a contract: every
        # push it carries has to end in a notification the reader can see. The clear push
        # deliberately showed nothing -- it closed the stale prompt and returned -- so each one
        # was a broken promise, and Safari answers a run of them by retiring the subscription.
        # Nothing about that is visible from the relay: getSubscription() starts returning null
        # on the handset while APNs goes on answering 201, so the log records deliveries to a
        # device that is no longer listening. Leaving blocked must therefore be silent on the
        # push channel; the stale notification is replaced in place by the next block, which
        # shares its tag.
        with loaded_relay() as relay:
            relay.last_statuses["w1:p1"] = "blocked"
            relay.last_blocked_prompts["w1:p1"] = ("p1", (), "Deploy?")
            agents = [{"pane_id": "w1:p1", "agent": "claude", "status": "idle",
                       "cwd": "/tmp/x", "project": "x", "host": "local", "remote": None}]

            push = mock.AsyncMock()
            with mock.patch.object(relay, "get_all_panes", return_value=(agents, [])), \
                 mock.patch.object(relay, "broadcast", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "send_web_push", new=push):
                asyncio.run(relay._poll_once())

            push.assert_not_awaited()
            # The prompt is still forgotten, so the next block counts as new and does notify.
            self.assertNotIn("w1:p1", relay.last_blocked_prompts)
            self.assertEqual(relay.last_statuses, {"w1:p1": "idle"})

    def test_stale_event_does_not_reseed_blocked_prompt_after_switch(self):
        # A queued agent_event that is already in hand (past reset's queue
        # drain) but whose processing straddles a reset_pane_state() must not
        # re-seed last_blocked_prompts with a stale fingerprint.
        with loaded_relay() as relay:
            event = {
                "type": "agent_event",
                "pane_id": "w1:p1",
                "agent": "claude",
                "status": "blocked",
                "cwd": "/tmp/x",
                "project": "x",
                "host": "local",
            }

            async def run_one_event():
                switched = asyncio.Event()

                async def switch_mid_broadcast(message):
                    if message.get("type") == "agents":
                        relay.reset_pane_state()          # simulates a switch landing
                        switched.set()

                with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                     mock.patch.object(relay, "read_pane", return_value="Deploy to prod?"), \
                     mock.patch.object(relay, "broadcast", side_effect=switch_mid_broadcast):
                    task = asyncio.create_task(relay.event_push())
                    try:
                        await relay.event_queue.put(event)
                        await asyncio.wait_for(switched.wait(), timeout=1)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

            asyncio.run(run_one_event())

            self.assertEqual(relay.last_blocked_prompts, {})

    def test_event_path_notifies_a_new_block_once(self):
        # The plugin's event beats the poll whenever it fires at all, and this path claims
        # last_blocked_prompts -- which is the same dict _poll_once reads to decide whether a
        # blocked pane is new. So a block announced here was a block the poll then called an
        # update and skipped the notification for, or skipped entirely on an unchanged
        # fingerprint: send_web_push never ran, and the notification was lost exactly when the
        # fast path worked. It must notify here, on the poll's own one-shot rule.
        with loaded_relay() as relay:
            event = {
                "type": "agent_event",
                "pane_id": "w1:p1",
                "agent": "claude",
                "status": "blocked",
                "cwd": "/tmp/x",
                "project": "x",
                "host": "local",
            }
            push = mock.AsyncMock()

            async def run_events(count):
                with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                     mock.patch.object(relay, "read_pane", return_value="Deploy to prod?"), \
                     mock.patch.object(relay, "broadcast", new=mock.AsyncMock()), \
                     mock.patch.object(relay, "send_web_push", new=push):
                    task = asyncio.create_task(relay.event_push())
                    try:
                        for _ in range(count):
                            await relay.event_queue.put(dict(event))
                            # event_push never calls task_done(), so the queue cannot be
                            # joined; give the task a turn to drain instead.
                            await asyncio.sleep(0.05)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

            asyncio.run(run_events(2))

            # One notification for the block; the re-broadcast is an update and stays quiet.
            self.assertEqual(push.await_count, 1)
            self.assertIn("w1:p1", relay.last_blocked_prompts)

    def test_reset_pane_state_drains_queued_events(self):
        # An event queued before a switch (never dequeued by event_push)
        # must not survive the switch to be processed afterward.
        with loaded_relay() as relay:
            event = {
                "type": "agent_event",
                "pane_id": "w1:p1",
                "agent": "claude",
                "status": "blocked",
                "cwd": "/tmp/x",
                "project": "x",
                "host": "local",
            }
            relay.event_queue.put_nowait(event)

            relay.reset_pane_state()

            self.assertTrue(relay.event_queue.empty())
            self.assertEqual(relay.agent_cache, {})
            self.assertEqual(relay.last_blocked_prompts, {})

    def test_apply_session_switch_updates_persists_and_resets(self):
        with loaded_relay() as relay:
            saved = {}
            relay.known_panes.add("w1:p1")

            with mock.patch.object(relay, "_save_active_sessions",
                                   side_effect=lambda: saved.update(relay.ACTIVE_SESSIONS)), \
                 mock.patch.object(relay, "audit"):
                ok, err, changed = relay.apply_session_switch(
                    "local", "default", names={"default", "personal"})

            self.assertTrue(ok)
            self.assertEqual(err, "")
            self.assertTrue(changed)
            self.assertEqual(relay.ACTIVE_SESSIONS[None], "default")
            self.assertEqual(saved[None], "default")
            self.assertEqual(relay.known_panes, set())   # reset happened

    def test_apply_session_switch_accepts_null_for_default_session(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "_save_active_sessions"), \
                 mock.patch.object(relay, "audit"):
                # None never touches the allowlist -- it means "follow herdr's own default".
                ok, err, changed = relay.apply_session_switch("local", None, names={"personal"})

            self.assertTrue(ok)
            self.assertTrue(changed)
            self.assertIsNone(relay.ACTIVE_SESSIONS[None])

    def test_apply_session_switch_rejects_unknown_session(self):
        # The value reaches a subprocess environment; it must be validated
        # against discovered names, never passed through. Names that merely
        # differ in case or extend a valid name must also be rejected -- a
        # denylist (e.g. a traversal/metacharacter filter) would let those
        # through, so this pins the exact-match allowlist specifically.
        with loaded_relay() as relay:
            relay.known_panes.add("w1:p1")
            before = dict(relay.ACTIVE_SESSIONS)
            with mock.patch.object(relay, "audit"):
                names = {"personal"}
                ok, err, changed = relay.apply_session_switch(
                    "local", "../../etc/passwd", names=names)
                self.assertFalse(ok)
                self.assertFalse(changed)
                self.assertIn("unknown session", err)

                ok, err, changed = relay.apply_session_switch("local", "personal2", names=names)
                self.assertFalse(ok)
                self.assertFalse(changed)
                self.assertIn("unknown session", err)

                ok, err, changed = relay.apply_session_switch("local", "Personal", names=names)
                self.assertFalse(ok)
                self.assertFalse(changed)
                self.assertIn("unknown session", err)

            self.assertEqual(relay.ACTIVE_SESSIONS, before)
            self.assertIn("w1:p1", relay.known_panes)

    def test_apply_session_switch_rejects_non_string_session(self):
        # session ends up in `x not in names` against a set; a list or dict
        # is unhashable there and must be rejected, not raise.
        with loaded_relay() as relay:
            before = dict(relay.ACTIVE_SESSIONS)
            with mock.patch.object(relay, "audit"):
                names = {"personal"}
                ok, err, changed = relay.apply_session_switch("local", ["personal"], names=names)
                self.assertFalse(ok)
                self.assertFalse(changed)
                self.assertIn("unknown session", err)

                ok, err, changed = relay.apply_session_switch(
                    "local", {"name": "personal"}, names=names)
                self.assertFalse(ok)
                self.assertFalse(changed)
                self.assertIn("unknown session", err)

            self.assertEqual(relay.ACTIVE_SESSIONS, before)

    def test_apply_session_switch_rejects_unknown_host(self):
        with loaded_relay() as relay:
            relay.REMOTES.clear()
            relay.known_panes.add("w1:p1")
            before = dict(relay.ACTIVE_SESSIONS)
            with mock.patch.object(relay, "audit"):
                ok, err, changed = relay.apply_session_switch(
                    "user@nope", "personal", names=None)

            self.assertFalse(ok)
            self.assertFalse(changed)
            self.assertIn("unknown host", err)
            self.assertEqual(relay.ACTIVE_SESSIONS, before)
            self.assertIn("w1:p1", relay.known_panes)

    def test_apply_session_switch_allows_stopped_session(self):
        with loaded_relay() as relay:
            # A stopped session is still selectable, and that property now lives in
            # session_switch_names -- it takes every entry's name, running or not.
            with mock.patch.object(relay, "get_sessions", return_value=[
                        {"name": "default", "running": False}]):
                names = relay.session_switch_names("local")
            self.assertEqual(names, {"default"})

            with mock.patch.object(relay, "_save_active_sessions"), \
                 mock.patch.object(relay, "audit"):
                ok, err, changed = relay.apply_session_switch("local", "default", names=names)

            self.assertTrue(ok)
            self.assertTrue(changed)

    def test_apply_session_switch_attributes_audit_to_caller(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "_save_active_sessions"), \
                 mock.patch.object(relay, "audit") as audit_mock:
                ok, err, changed = relay.apply_session_switch(
                    "local", "default", ip="10.0.0.5", device="phone", names={"default"})

            self.assertTrue(ok)
            self.assertTrue(changed)
            audit_mock.assert_called_once_with(
                "session_switch", "10.0.0.5", "phone", "",
                "host=local session=default")

    def test_apply_session_switch_completes_when_persistence_fails(self):
        # A save failure must not leave the switch half-applied: pane state
        # still has to reset and the action still has to audit, or a stale
        # cache under the new session is exactly the cross-session leak the
        # reset exists to prevent.
        with loaded_relay() as relay:
            relay.known_panes.add("w1:p1")
            with mock.patch.object(relay, "_save_active_sessions",
                                   side_effect=OSError("disk full")), \
                 mock.patch.object(relay, "audit") as audit_mock:
                ok, err, changed = relay.apply_session_switch(
                    "local", "default", names={"default"})

            self.assertTrue(ok)
            self.assertEqual(err, "")
            self.assertTrue(changed)
            self.assertEqual(relay.ACTIVE_SESSIONS[None], "default")
            self.assertEqual(relay.known_panes, set())   # reset still happened
            audit_mock.assert_called_once()

    def test_apply_session_switch_is_noop_when_already_active(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "_save_active_sessions"), \
                 mock.patch.object(relay, "audit"):
                ok, err, changed = relay.apply_session_switch(
                    "local", "default", names={"default"})
                self.assertTrue(ok)
                self.assertTrue(changed)   # the real switch

                relay.known_panes.add("w1:p1")
                ok, err, changed = relay.apply_session_switch(
                    "local", "default", names={"default"})

            self.assertTrue(ok)
            self.assertEqual(err, "")
            self.assertFalse(changed)   # the no-op re-selection
            self.assertIn("w1:p1", relay.known_panes)

    def test_session_switch_names_reports_an_unknown_host_as_none(self):
        """None, not an empty set: the handler passes it straight through, and an empty set
        would be indistinguishable from a host with no sessions on it."""
        with loaded_relay() as relay:
            relay.REMOTES.clear()
            with mock.patch.object(relay, "get_sessions") as sessions:
                self.assertIsNone(relay.session_switch_names("user@nope"))
            sessions.assert_not_called()

    def test_apply_session_switch_will_not_run_without_an_allowlist(self):
        """`names` is keyword-only with no default so this function cannot reach a blocking
        call. A caller that forgets it must fail loudly, not fall back to reading the list."""
        with loaded_relay() as relay:
            with self.assertRaises(TypeError):
                relay.apply_session_switch("local", "default")

    def test_an_empty_allowlist_rejects_every_named_session(self):
        """Fail closed: a source whose session list could not be read must not become a source
        where any name is accepted -- the value ends up interpolated into an ssh argv."""
        with loaded_relay() as relay:
            before = dict(relay.ACTIVE_SESSIONS)
            with mock.patch.object(relay, "audit"):
                for names in (set(), None):
                    with self.subTest(names=names):
                        ok, err, changed = relay.apply_session_switch(
                            "local", "default", names=names)
                        self.assertFalse(ok)
                        self.assertFalse(changed)
                        self.assertIn("unknown session", err)
            self.assertEqual(relay.ACTIVE_SESSIONS, before)

            # ...but following herdr's own default still works, since that names nothing.
            with mock.patch.object(relay, "_save_active_sessions"), \
                 mock.patch.object(relay, "audit"):
                ok, err, changed = relay.apply_session_switch("local", None, names=None)
            self.assertTrue(ok)
            self.assertTrue(changed)

    def test_sessions_message_shape(self):
        with loaded_relay() as relay:
            relay.REMOTES.clear()
            relay.ACTIVE_SESSIONS.clear()
            relay.ACTIVE_SESSIONS[None] = "personal"

            with mock.patch.object(relay, "get_sessions", return_value=[
                        {"name": "default", "running": False},
                        {"name": "personal", "running": True}]):
                message = relay.sessions_message()

            self.assertEqual(message["type"], "sessions")
            self.assertEqual(len(message["sources"]), 1)
            source = message["sources"][0]
            self.assertEqual(source["host"], "local")
            self.assertEqual(source["active"], "personal")
            self.assertEqual(
                source["sessions"],
                [{"name": "default", "running": False},
                 {"name": "personal", "running": True}],
            )

    def test_sessions_message_includes_each_remote(self):
        with loaded_relay() as relay:
            relay.REMOTES[:] = ["user@host"]
            relay.ACTIVE_SESSIONS.clear()

            with mock.patch.object(relay, "get_sessions", return_value=[]) as get_sessions:
                message = relay.sessions_message()

            self.assertEqual([s["host"] for s in message["sources"]],
                             ["local", "user@host"])
            # Pins per-source correctness: a call to get_sessions() with no
            # `remote` (always listing LOCAL) would produce the same host
            # list above but silently report local sessions under every
            # remote's host.
            get_sessions.assert_has_calls(
                [mock.call(remote=None), mock.call(remote="user@host")]
            )

    def test_broadcast_sessions_skips_send_when_generation_changes_mid_build(self):
        # get_sessions() is called synchronously while building the message;
        # if a switch lands (bumping POLL_GENERATION) during that build, the
        # message reflects a mix of pre/post-switch state and must not go out.
        with loaded_relay() as relay:
            def stale_get_sessions(remote=None):
                relay.reset_pane_state()  # simulates a switch landing mid-build
                return []

            with mock.patch.object(relay, "get_sessions", side_effect=stale_get_sessions), \
                 mock.patch.object(relay, "broadcast", new=mock.AsyncMock()) as broadcast_mock:
                asyncio.run(relay.broadcast_sessions())

            broadcast_mock.assert_not_awaited()

    def test_session_switch_applies_with_caller_identity_then_broadcasts_acks_and_repolls(self):
        with loaded_relay() as relay:
            request_id = "switch-1"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "session_switch",
                    "host": "user@host",
                    "session": "personal",
                    "request_id": request_id,
                })],
                headers={"X-Herdr-Remote-Command": "1"},
            )
            order = []

            def fake_apply(host, session, ip, device, *, names):
                order.append(("apply", host, session, ip, device, names))
                return True, "", True

            async def fake_broadcast_sessions():
                order.append(("broadcast_sessions",))

            async def fake_poll_once():
                order.append(("poll_once",))

            async def record_send(message):
                order.append(("send", message))

            ws.send = record_send

            with mock.patch.object(relay, "session_switch_names", return_value={"personal"}), \
                 mock.patch.object(relay, "apply_session_switch", side_effect=fake_apply) as apply_mock, \
                 mock.patch.object(relay, "broadcast_sessions", side_effect=fake_broadcast_sessions), \
                 mock.patch.object(relay, "_poll_once", side_effect=fake_poll_once):
                asyncio.run(relay.handle_client(ws))

            apply_mock.assert_called_once_with(
                "user@host", "personal", "127.0.0.1", "script", names={"personal"})
            self.assertEqual(
                [step[0] for step in order],
                ["apply", "broadcast_sessions", "send", "poll_once"],
            )
            self.assertEqual(
                json.loads(order[2][1]),
                {
                    "type": "command_result",
                    "command": "session_switch",
                    "request_id": request_id,
                    "ok": True,
                },
            )

    def test_session_switch_rejected_sends_error_with_request_id_and_skips_broadcast(self):
        with loaded_relay() as relay:
            request_id = "switch-2"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "session_switch",
                    "host": "bogus",
                    "session": "default",
                    "request_id": request_id,
                })],
                headers={"X-Herdr-Remote-Command": "1"},
            )

            with mock.patch.object(relay, "session_switch_names", return_value=None), \
                 mock.patch.object(
                        relay, "apply_session_switch",
                        return_value=(False, "unknown host: bogus", False)) as apply_mock, \
                 mock.patch.object(relay, "broadcast_sessions", new=mock.AsyncMock()) as broadcast_mock, \
                 mock.patch.object(relay, "_poll_once", new=mock.AsyncMock()) as poll_mock:
                asyncio.run(relay.handle_client(ws))

            apply_mock.assert_called_once_with(
                "bogus", "default", "127.0.0.1", "script", names=None)
            self.assertEqual(
                json.loads(ws.sent[-1]),
                {
                    "type": "error",
                    "message": "unknown host: bogus",
                    "request_id": request_id,
                },
            )
            broadcast_mock.assert_not_awaited()
            poll_mock.assert_not_awaited()

    def test_session_switch_noop_acks_without_broadcast_or_repoll(self):
        # apply_session_switch's own no-op short-circuit (skipping the
        # blocking `herdr session list` call and the pane-state reset) is
        # defeated if the handler runs the broadcast + re-poll anyway --
        # those are exactly the expensive part `changed` exists to let the
        # handler skip.
        with loaded_relay() as relay:
            request_id = "switch-3"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "session_switch",
                    "host": "local",
                    "session": "default",
                    "request_id": request_id,
                })],
                headers={"X-Herdr-Remote-Command": "1"},
            )

            with mock.patch.object(relay, "session_switch_names", return_value={"default"}), \
                 mock.patch.object(
                        relay, "apply_session_switch",
                        return_value=(True, "", False)) as apply_mock, \
                 mock.patch.object(relay, "broadcast_sessions", new=mock.AsyncMock()) as broadcast_mock, \
                 mock.patch.object(relay, "_poll_once", new=mock.AsyncMock()) as poll_mock:
                asyncio.run(relay.handle_client(ws))

            apply_mock.assert_called_once_with(
                "local", "default", "127.0.0.1", "script", names={"default"})
            broadcast_mock.assert_not_awaited()
            poll_mock.assert_not_awaited()
            self.assertEqual(
                json.loads(ws.sent[-1]),
                {
                    "type": "command_result",
                    "command": "session_switch",
                    "request_id": request_id,
                    "ok": True,
                },
            )


class RelayResponseTests(unittest.TestCase):
    def test_respond_sends_correlated_acknowledgement(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            relay.known_panes.add(pane_id)
            content = "yes, single permission"
            request_id = "request-123"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, content),
                    "text": "yes",
                    "request_id": request_id,
                })],
                headers={"X-Herdr-Remote-Command": "1"},
            )
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay.subprocess, "run", return_value=completed):
                asyncio.run(relay.handle_client(ws))

            self.assertEqual(
                json.loads(ws.sent[-1]),
                {
                    "type": "command_result",
                    "command": "respond",
                    "ok": True,
                    "request_id": request_id,
                },
            )

    def test_respond_strips_crlf_and_sends_canonical_text_before_enter(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            remote = "agent-host"
            relay.known_panes.add(pane_id)
            relay.pane_remote_map[pane_id] = remote
            content = "yes, single permission"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, content),
                    "text": "  yes\r\n",
                })]
            )
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay.subprocess, "run", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))

            # Built from the relay's own option list: the flags are its business (it added
            # connection multiplexing), the ORDER -- options, then target, then remote binary --
            # is the contract this test is here to hold.
            command_prefix = ["ssh", *relay.SSH_BASE_ARGS, remote, relay.REMOTE_HERDR]
            self.assertEqual(
                [call.args[0] for call in run.call_args_list],
                [
                    [*command_prefix, "pane", "send-text", pane_id, "yes"],
                    [*command_prefix, "pane", "send-keys", pane_id, "Enter"],
                ],
            )
            for call in run.call_args_list:
                self.assertFalse(any("\r" in arg or "\n" in arg for arg in call.args[0]))

    def test_respond_does_not_send_enter_when_send_text_fails(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            relay.known_panes.add(pane_id)
            content = "yes, single permission"
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, content),
                    "text": "yes",
                })]
            )
            failed = subprocess.CompletedProcess([], 1, stdout="", stderr="failed")

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay.subprocess, "run", return_value=failed) as run:
                asyncio.run(relay.handle_client(ws))

            run.assert_called_once()
            self.assertEqual(
                run.call_args.args[0],
                [relay.HERDR, "pane", "send-text", pane_id, "yes"],
            )



    def _send_text(self, relay, returncode, stderr=""):
        pane_id = "pane-1"
        relay.known_panes.add(pane_id)
        ws = _FakeWebSocket([json.dumps({
            "type": "send_text", "pane_id": pane_id, "text": "hello", "request_id": "r1",
        })])
        result = subprocess.CompletedProcess([], returncode, stdout="", stderr=stderr)
        with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
             mock.patch.object(relay.subprocess, "run", return_value=result):
            asyncio.run(relay.handle_client(ws))
        return [json.loads(m) for m in ws.sent]

    def test_send_text_acknowledges_a_delivered_text(self):
        with loaded_relay() as relay:
            self.assertIn(
                {"type": "command_result", "command": "send_text", "ok": True, "request_id": "r1"},
                self._send_text(relay, 0),
            )

    def test_send_text_reports_a_text_herdr_did_not_deliver(self):
        # A failed send used to be dropped silently: the client had already cleared its box.
        with loaded_relay() as relay:
            sent = self._send_text(relay, 1, stderr="herdr: send-text failed")
            self.assertIn(
                {"type": "error", "message": "text was not delivered", "scope": "send_text",
                 "pane_id": "pane-1", "request_id": "r1"},
                sent,
            )
            self.assertFalse(any(m.get("type") == "command_result" for m in sent))

    def test_a_refused_respond_names_its_scope_and_pane(self):
        # Free text to a blocked pane whose menu the relay cannot read is refused; the client
        # needs to know it was THIS text, for THIS pane, to put it back in the box.
        with loaded_relay() as relay:
            pane_id = "pane-1"
            relay.known_panes.add(pane_id)
            content = "some menu the relay cannot parse"
            ws = _FakeWebSocket([json.dumps({
                "type": "respond", "pane_id": pane_id, "text": "please look again",
                "prompt_id": relay.question_prompt_id(pane_id, content),
            })])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "pane_is_omp", return_value=False):
                asyncio.run(relay.handle_client(ws))
            errors = [json.loads(m) for m in ws.sent if json.loads(m).get("type") == "error"]
            self.assertEqual(len(errors), 1)
            self.assertEqual(errors[0]["scope"], "respond")
            self.assertEqual(errors[0]["pane_id"], pane_id)


class RelayQuestionTests(unittest.TestCase):
    ASK_SCREEN = """
╭─ Ask ─╮
│ Which color? │
│   Red │
│    Blue │
│    Green │
│    Other (type your own) │
│ Enter select · ↑/↓ move · Esc cancel │
╰───────╯
"""
    MULTI_SCREEN = """
╭─ Ask ─╮
│ Which capabilities? │
│   Color output │
│    Nerd Font │
│    Mobile layout │
│    Other (type your own) │
╰───────╯
"""

    MULTI_SELECTED_SCREEN = """
╭─ Ask ─╮
│ capabilities    Submit │
│ Which capabilities? │
│    Color output │
│   Nerd Font │
│    Mobile layout │
│    Other (type your own) │
╰───────╯
"""


    def test_detects_live_omp_question_options_and_cursor(self):
        with loaded_relay() as relay:
            question = relay.detect_question(self.ASK_SCREEN)

            self.assertIsNotNone(question)
            self.assertEqual(
                [option["label"] for option in question["options"]],
                ["Red", "Blue", "Green", relay.QUESTION_OTHER],
            )
            self.assertEqual(question["selected_index"], 0)
            self.assertEqual(relay.detect_options(self.ASK_SCREEN), ["Red", "Blue", "Green"])

    def test_prompt_identity_includes_question_text(self):
        first_prompt = self.ASK_SCREEN.replace("Which color?", "Which environment?")
        second_prompt = self.ASK_SCREEN.replace("Which color?", "Delete all data?")

        with loaded_relay() as relay:
            self.assertNotEqual(
                relay.question_prompt_id("pane-1", first_prompt),
                relay.question_prompt_id("pane-1", second_prompt),
            )

    def test_long_questions_with_identical_options_have_distinct_identity(self):
        first_prompt = "Which deployment target should receive this very long request?\n" + "\n".join(
            f"detail line {index}" for index in range(35)
        ) + "\n  staging\n   production\n   Other (type your own)"
        second_prompt = first_prompt.replace(
            "Which deployment target should receive this very long request?",
            "Which database should receive this very long request?",
        )

        with loaded_relay() as relay:
            self.assertNotEqual(
                relay.question_prompt_id("pane-1", first_prompt),
                relay.question_prompt_id("pane-1", second_prompt),
            )

    def test_read_pane_preserves_long_question_for_prompt_identity(self):
        def pane_output(question):
            return "\n".join([
                question,
                *(f"detail line {index}" for index in range(35)),
                "  staging",
                "   production",
                "   Other (type your own)",
            ])

        with loaded_relay() as relay:
            with mock.patch.object(
                relay,
                "run_herdr",
                side_effect=[
                    pane_output("Which deployment target should receive this request?"),
                    pane_output("Which database should receive this request?"),
                ],
            ):
                first = relay.read_pane("pane-1")
                second = relay.read_pane("pane-1")

            self.assertNotEqual(
                relay.question_prompt_id("pane-1", first),
                relay.question_prompt_id("pane-1", second),
            )

    def test_prompt_identity_ignores_multi_selection_state(self):
        with loaded_relay() as relay:
            self.assertEqual(
                relay.question_prompt_id("pane-1", self.MULTI_SCREEN),
                relay.question_prompt_id("pane-1", self.MULTI_SELECTED_SCREEN),
            )

    def test_unknown_blocked_prompt_has_no_approval_fallback(self):
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "omp", "project", "local", "What name?")

            self.assertEqual(message["options"], [])
            self.assertEqual(message["interaction"], "prompt")

    def test_question_choice_moves_from_live_cursor_before_enter(self):
        with loaded_relay() as relay:
            question = relay.detect_question(self.ASK_SCREEN)
            with mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                delivered = relay.respond_to_question(
                    "pane-1", "Blue", question, remote="agent-host"
                )

            self.assertTrue(delivered)
            mutate.assert_called_once_with(
                "pane", "send-keys", "pane-1", "Down", "Enter", remote="agent-host"
            )

    def test_custom_question_answer_waits_for_editor_then_submits(self):
        with loaded_relay() as relay:
            question = relay.detect_question(self.ASK_SCREEN)
            with mock.patch.object(
                relay,
                "read_pane",
                return_value="Custom answer: Which color?\n>\nenter or ctrl+q submit",
            ), mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                delivered = relay.respond_to_question(
                    "pane-1", "Purple", question, remote=None
                )

            self.assertTrue(delivered)
            self.assertEqual(
                mutate.call_args_list,
                [
                    mock.call("pane", "send-keys", "pane-1", "Down", "Down", "Down", "Enter", remote=None),
                    mock.call("pane", "send-text", "pane-1", "Purple", remote=None),
                    mock.call("pane", "send-keys", "pane-1", "Enter", remote=None),
                ],
            )



    def test_multi_question_toggle_and_done_submission_use_live_cursor(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=True), \
                 mock.patch.object(
                     relay,
                     "read_pane",
                     side_effect=[self.MULTI_SCREEN, self.MULTI_SELECTED_SCREEN],
                 ), mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                toggled = relay.toggle_question_option("pane-1", "Nerd Font")
                submitted = relay.submit_multi_question("pane-1")

            self.assertTrue(toggled)
            self.assertTrue(submitted)
            self.assertEqual(
                mutate.call_args_list,
                [
                    mock.call("pane", "send-keys", "pane-1", "Down", remote=None),
                    mock.call("pane", "send-keys", "pane-1", "Enter", remote=None),
                    mock.call("pane", "send-keys", "pane-1", "Tab", "Enter", remote=None),
                ],
            )

    def test_non_omp_checkbox_prompt_never_uses_question_navigation(self):
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "claude", "project", "local", self.MULTI_SCREEN)

            self.assertEqual(message["interaction"], "prompt")
            self.assertEqual(message["options"], [])

    def test_arbitrary_response_is_rejected_for_non_question_prompt(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            relay.known_panes.add(pane_id)
            content = "Approve this tool?"
            ws = _FakeWebSocket([
                json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, content),
                    "text": "run arbitrary command",
                })
            ])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                asyncio.run(relay.handle_client(ws))

            mutate.assert_not_called()
            self.assertIn("detected question", json.loads(ws.sent[-1])["message"])

    def test_stale_standard_approval_is_rejected_before_delivery(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            old_content = "Run read-only status command?\nyes, single permission"
            current_content = "Delete production data?\nyes, single permission"
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([
                json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, old_content),
                    "text": "yes, single permission",
                })
            ])

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=current_content), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                asyncio.run(relay.handle_client(ws))

            mutate.assert_not_called()
            self.assertIn("prompt changed", json.loads(ws.sent[-1])["message"])

    def test_stale_custom_editor_response_is_rejected_before_delivery(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            old_content = "Enter your response:\nWhich environment?"
            current_content = "Enter your response:\nType the production deletion token"
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([
                json.dumps({
                    "type": "respond",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, old_content),
                    "text": "staging",
                })
            ])

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=current_content), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                asyncio.run(relay.handle_client(ws))

            mutate.assert_not_called()
            self.assertIn("prompt changed", json.loads(ws.sent[-1])["message"])

    def test_stale_standard_approval_key_is_rejected_before_delivery(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            old_content = "Run read-only status command?\nyes, single permission"
            current_content = "Delete production data?\nyes, single permission"
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([
                json.dumps({
                    "type": "send_keys",
                    "pane_id": pane_id,
                    "prompt_id": relay.question_prompt_id(pane_id, old_content),
                    "keys": ["1"],
                })
            ])

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=current_content), \
                 mock.patch.object(relay, "run_herdr_result") as run:
                asyncio.run(relay.handle_client(ws))

            run.assert_not_called()
            self.assertIn("prompt changed", json.loads(ws.sent[-1])["message"])


class HerdiScannerParityTests(unittest.TestCase):
    """Herdi ports detect_numbered_options to Swift. Both read the same fixtures against the same
    expected output, so a change to one scanner that the other does not get fails here or in
    herdi-mac/test.sh."""

    ROOT = Path(__file__).resolve().parents[1] / "herdi-mac" / "Tests" / "PromptScan"

    def test_the_relay_reads_each_fixture_as_herdi_expects(self):
        expected = json.loads((self.ROOT / "expected.json").read_text(encoding="utf-8"))
        self.assertTrue(expected)
        with loaded_relay() as relay:
            for name, labels in sorted(expected.items()):
                with self.subTest(fixture=name):
                    text = (self.ROOT / "fixtures" / f"{name}.txt").read_text(encoding="utf-8")
                    self.assertEqual(relay.detect_numbered_options(text), labels)


class RelayKeyGrammarTests(unittest.TestCase):
    """The relay forwards keys in herdr's grammar, not tmux's.

    Live-verified against herdr 0.8.0 (protocol 19) on a throwaway session: `C-c` is the only
    tmux-style spelling herdr still aliases, `BSpace` was never valid, and the `+`-joined chords
    the web app composes at runtime are.
    """

    # herdr matches special names case-insensitively, so a client spelling `esc` or `shift+tab`
    # in lower case is not wrong.
    ACCEPTED = ("ctrl+c", "shift+tab", "alt+Up", "ctrl+shift+p", "C-c", "Enter", "Escape",
                "esc", "tab", "Space", "Backspace", "F5", "f12", "Up", "1", "y")
    # PageUp/PageDown/Home/End are accepted by the RELAY but refused by herdr in every spelling
    # (re-probed on 0.8.2); they leave as CSI bytes through `pane send-text`. Insert and Delete are
    # equally refused by herdr and deliberately not covered, which is why they stay rejected here.
    ACCEPTED = ACCEPTED + ("PageUp", "pagedown", "Home", "End", "ctrl+Home", "shift+PageUp")
    REJECTED = ("BSpace", "BTab", "PgUp", "Insert", "Delete",
                "C-u", "M-x", "cmd+q", "ctrl+", "+c", "", "nonsense",
                "ctrl+ctrl+c", "ctrl+ctrl+Home")

    def test_key_grammar_matches_what_herdr_accepts(self):
        with loaded_relay() as relay:
            for key in self.ACCEPTED:
                with self.subTest(key=key):
                    self.assertTrue(relay.key_is_allowed(key), f"{key!r} must be forwarded")
            for key in self.REJECTED:
                with self.subTest(key=key):
                    self.assertFalse(relay.key_is_allowed(key), f"{key!r} must be refused")

    def test_non_string_keys_are_refused(self):
        with loaded_relay() as relay:
            for key in (None, 1, ["ctrl", "c"], {"key": "c"}):
                with self.subTest(key=key):
                    self.assertFalse(relay.key_is_allowed(key))

    def test_send_keys_forwards_a_modifier_chord_the_web_app_composes(self):
        """The Ctrl presets in web/index.html were rejected wholesale by the old allowlist."""
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "send_keys",
                "pane_id": pane_id,
                "keys": ["ctrl+c"],
                "request_id": "req-1",
            })])
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))

            self.assertEqual(
                run.call_args.args,
                ("pane", "send-keys", pane_id, "ctrl+c"),
            )
            self.assertEqual(
                [json.loads(message) for message in ws.sent],
                [{"type": "command_result", "command": "send_keys", "ok": True, "request_id": "req-1"}],
            )

    def test_send_keys_refuses_an_empty_or_non_list_keys_field(self):
        pane_id = "w0:p1"
        for keys in ([], "ctrl+c", None):
            with self.subTest(keys=keys):
                with loaded_relay() as relay:
                    relay.known_panes.add(pane_id)
                    ws = _FakeWebSocket([json.dumps({
                        "type": "send_keys", "pane_id": pane_id, "keys": keys,
                    })])
                    with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                         mock.patch.object(relay, "read_pane", return_value=""), \
                         mock.patch.object(relay, "run_herdr_result") as run:
                        asyncio.run(relay.handle_client(ws))
                    run.assert_not_called()
                    self.assertEqual(json.loads(ws.sent[0])["type"], "error")

    def test_a_refused_key_is_named_and_logged(self):
        """The refusal returns above the log line, so it used to leave no trace at all.

        That is precisely the case worth diagnosing -- a client newer than the relay it talks to --
        so both the message and the log say which key, and only which key.
        """
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "send_keys", "pane_id": pane_id, "keys": ["Enter", "Insert"],
            })])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result") as run, \
                 mock.patch.object(relay.log, "warning") as warned:
                asyncio.run(relay.handle_client(ws))
            run.assert_not_called()
            message = json.loads(ws.sent[0])["message"]
            self.assertIn("Insert", message)
            self.assertNotIn("Enter", message, "only the refused key belongs in the message")
            self.assertTrue(
                any("Insert" in str(call) for call in warned.call_args_list),
                "the refused key must reach the log")


class RelayCsiKeyTests(unittest.TestCase):
    """Keys herdr refuses outright, delivered as the CSI bytes a terminal would send.

    Live-probed on herdr 0.8.2: `pane send-keys` answers `unsupported key PageUp` to every
    spelling of PageUp/PageDown/Home/End, while `pane send-text` passes ESC through byte for byte
    (`cat -v` in a throwaway pane showed `^[[5~`). `less` on a 500-line file then paged from row 1
    to row 70 on ESC[6~ and back on ESC[5~, so a real TUI reads the bytes AS the key.
    """

    # xterm's encoding: 1 + shift(1) + alt(2) + ctrl(4). The tilde keys carry the modifier as a
    # second parameter; the letter keys grow a leading `1;` they do not have when bare.
    EXPECTED = {
        "PageUp": "\x1b[5~",
        "PageDown": "\x1b[6~",
        "pageup": "\x1b[5~",
        "Home": "\x1b[H",
        "End": "\x1b[F",
        "ctrl+Home": "\x1b[1;5H",
        "ctrl+End": "\x1b[1;5F",
        "shift+PageUp": "\x1b[5;2~",
        "alt+PageDown": "\x1b[6;3~",
        "ctrl+shift+Home": "\x1b[1;6H",
    }

    def test_sequences_match_the_terminal_encoding(self):
        with loaded_relay() as relay:
            for key, sequence in self.EXPECTED.items():
                with self.subTest(key=key):
                    self.assertEqual(relay.key_escape_sequence(key), sequence)

    def test_keys_herdr_can_send_itself_get_no_sequence(self):
        """An empty return is what routes a key to `send-keys`, so it must stay empty."""
        with loaded_relay() as relay:
            for key in ("Enter", "Escape", "ctrl+c", "Up", "C-c", "y", "F5", "Delete", "Insert"):
                with self.subTest(key=key):
                    self.assertEqual(relay.key_escape_sequence(key), "")

    def test_a_malformed_modifier_resolves_to_nothing_rather_than_the_bare_key(self):
        """Silently dropping the modifier would send Home when the client asked for cmd+Home."""
        with loaded_relay() as relay:
            for key in ("cmd+Home", "ctrl+ctrl+Home", "super+End", "ctrl+", "+Home", None, 5):
                with self.subTest(key=key):
                    self.assertEqual(relay.key_escape_sequence(key), "")

    def test_a_page_key_goes_out_as_text_not_as_a_key(self):
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "send_keys", "pane_id": pane_id, "keys": ["PageUp"], "request_id": "req-1",
            })])
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(run.call_args.args, ("pane", "send-text", pane_id, "\x1b[5~"))
            self.assertEqual(
                [json.loads(message) for message in ws.sent],
                [{"type": "command_result", "command": "send_keys", "ok": True, "request_id": "req-1"}],
            )

    def test_a_mixed_queue_keeps_its_order_across_the_two_channels(self):
        """The key queue composes arbitrary runs, and [Escape, PageUp, Enter] must arrive so."""
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "send_keys", "pane_id": pane_id,
                "keys": ["Escape", "PageUp", "PageDown", "Enter"],
            })])
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(
                [call.args for call in run.call_args_list],
                [
                    ("pane", "send-keys", pane_id, "Escape"),
                    # One call, because a run of CSI keys concatenates into one text argument.
                    ("pane", "send-text", pane_id, "\x1b[5~\x1b[6~"),
                    ("pane", "send-keys", pane_id, "Enter"),
                ],
            )

    def test_a_failing_text_call_reports_and_stops(self):
        """A half-delivered queue must not answer ok, and must not send the rest."""
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "send_keys", "pane_id": pane_id, "keys": ["PageUp", "Enter"],
            })])
            failed = subprocess.CompletedProcess([], 1, stdout="", stderr="nope")
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result", return_value=failed) as run:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(len(run.call_args_list), 1)
            self.assertEqual(json.loads(ws.sent[0])["type"], "error")


class RelayCommandTests(unittest.TestCase):
    def test_command_connection_skips_snapshot_and_correlates_ack(self):
        with loaded_relay() as relay:
            pane_id = "pane-1"
            request_id = "request-123"
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket(
                [json.dumps({
                    "type": "send_keys",
                    "pane_id": pane_id,
                    "keys": ["C-c"],
                    "request_id": request_id,
                })],
                headers={"X-Herdr-Remote-Command": "1"},
            )
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")

            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()) as snapshot, \
                 mock.patch.object(relay, "read_pane", return_value=""), \
                 mock.patch.object(relay, "run_herdr_result", return_value=completed):
                asyncio.run(relay.handle_client(ws))

            snapshot.assert_not_awaited()
            self.assertEqual(
                json.loads(ws.sent[-1]),
                {
                    "type": "command_result",
                    "command": "send_keys",
                    "ok": True,
                    "request_id": request_id,
                },
            )


class RelayEventPushTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocked_agent_event_broadcasts_snapshot_before_blocked_prompt(self):
        complete_snapshot = [
            {
                "pane_id": "event-pane",
                "agent": "omp",
                "status": "blocked",
                "cwd": "/projects/current",
                "project": "current",
                "host": "local",
                "remote": None,
            },
            {
                "pane_id": "unrelated-pane",
                "agent": "claude",
                "status": "idle",
                "cwd": "/projects/other",
                "project": "other",
                "host": "agent-host",
                "remote": "agent-host",
            },
        ]
        event = {
            "type": "agent_event",
            "pane_id": "event-pane",
            "agent": "omp",
            "status": "blocked",
            "cwd": "/projects/current",
            "project": "current",
            "host": "local",
        }
        fallback_agent = {
            "pane_id": "event-pane",
            "agent": "omp",
            "status": "blocked",
            "cwd": "/projects/current",
            "project": "current",
            "host": "local",
            "remote": "existing-host",
        }

        cases = (
            ("complete", complete_snapshot, complete_snapshot),
            ("empty", [], [fallback_agent]),
        )
        for case, snapshot, expected_agents in cases:
            with self.subTest(case=case), loaded_relay() as relay:
                relay.known_panes.update({"event-pane", "stale-pane"})
                relay.pane_remote_map["event-pane"] = "existing-host"
                relay.pane_remote_map["stale-pane"] = "old-host"
                relay.last_statuses["stale-pane"] = "idle"
                messages = []
                broadcasts_complete = asyncio.Event()

                async def capture_broadcast(message):
                    messages.append(message)
                    if len(messages) == 2:
                        broadcasts_complete.set()

                with mock.patch.object(
                    relay, "get_all_panes", return_value=(snapshot, [])
                ), mock.patch.object(
                    relay, "read_pane", return_value="approve all pending"
                ) as read_pane, mock.patch.object(
                    relay, "broadcast", side_effect=capture_broadcast
                ):
                    task = asyncio.create_task(relay.event_push())
                    try:
                        await relay.event_queue.put(event)
                        await asyncio.wait_for(broadcasts_complete.wait(), timeout=1)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

                expected_prompt_id = relay.question_prompt_id("event-pane", "approve all pending")
                # update_pane_maps stamps last_active_at/last_seen_at onto the records on their way
                # out (stamp_activity). Asserted here as present-on-every-agent, then dropped, so
                # this test stays about the ORDER of the two broadcasts.
                for agent in messages[0]["agents"]:
                    self.assertIn("last_active_at", agent)
                    self.assertIn("last_seen_at", agent)
                    del agent["last_active_at"], agent["last_seen_at"]
                self.assertEqual(
                    messages,
                    [
                        {"type": "agents", "agents": expected_agents, "panes": []},
                        {
                            "type": "blocked",
                            "pane_id": "event-pane",
                            "agent": "omp",
                            "project": "current",
                            "host": "local",
                            "prompt": "approve all pending",
                            "prompt_id": expected_prompt_id,
                            "options": relay.SUBAGENT_OPTIONS,
                            "multi_options": [],
                            "selected_options": [],
                            "interaction": "prompt",
                            "text_field": False,
                            "text_value": "",
                            "multi": False,
                            "update": False,
                        },
                    ],
                )
                expected_event_remote = expected_agents[0].get("remote")
                read_pane.assert_called_once_with(
                    "event-pane", remote=expected_event_remote
                )
                expected_pane_ids = {agent["pane_id"] for agent in expected_agents}
                expected_remote_map = {
                    agent["pane_id"]: agent.get("remote") for agent in expected_agents
                }
                self.assertEqual(relay.known_panes, expected_pane_ids)
                self.assertEqual(relay.pane_remote_map, expected_remote_map)
                self.assertNotIn("stale-pane", relay.last_statuses)


class RelayTerminalTitleTests(unittest.TestCase):
    """The title is live activity or it is the harness saying its own name -- never a session."""

    def test_a_working_agents_activity_survives_and_the_banner_does_not(self):
        with loaded_relay() as relay:
            # What a working claude puts there.
            self.assertEqual(relay.activity_title("fix P0, draft the P1 plan", "claude"),
                             "fix P0, draft the P1 plan")
            # What an idle or done one leaves behind. Measured on one real host: of nine agent
            # panes, seven reported no title and the two that did reported exactly this.
            self.assertEqual(relay.activity_title("Claude Code", "claude"), "")
            self.assertEqual(relay.activity_title("\u2733 Claude Code", "claude"), "")
            # Prefix matching, so a new harness needs no entry in a list.
            self.assertEqual(relay.activity_title("Codex", "codex"), "")
            self.assertEqual(relay.activity_title("OpenCode", "opencode"), "")
            self.assertEqual(relay.activity_title(None, "claude"), "")
            self.assertEqual(relay.activity_title("   ", "claude"), "")
            # A title that merely mentions the harness is still a title.
            self.assertEqual(relay.activity_title("porting the claude reader", "claude"),
                             "porting the claude reader")
            # No agent name to compare against: nothing is a banner.
            self.assertEqual(relay.activity_title("Claude Code", ""), "Claude Code")

    def test_the_agents_entry_carries_the_activity_and_drops_the_banner(self):
        listing = json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "agent": "claude", "agent_status": "working",
             "cwd": "/w/herdr", "workspace_id": "w1", "tab_id": "w1:t1",
             "terminal_title_stripped": "fix the poll"},
            {"pane_id": "w1:p2", "agent": "claude", "agent_status": "done",
             "cwd": "/w/herdr", "workspace_id": "w1", "tab_id": "w1:t1",
             "terminal_title_stripped": "Claude Code"},
        ]}})
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=listing), \
                 mock.patch.object(relay, "get_workspace_labels", return_value={}):
                agents = relay.get_agents_from_host()
            self.assertEqual([a["title"] for a in agents], ["fix the poll", ""])


class RelayPollBlockedDedupTests(unittest.IsolatedAsyncioTestCase):
    BLOCKED_AGENT = {
        "pane_id": "w1:p1",
        "agent": "opencode",
        "status": "blocked",
        "cwd": "/w",
        "project": "proj",
        "host": "local",
        "remote": None,
    }

    async def test_animated_blocked_pane_notifies_once_then_marks_resends_as_updates(self):
        """A pane parked in `blocked` with an animated TUI (spinner/timer) churns
        its content -- and therefore its prompt_id -- on every 2s poll. Clients
        still get every re-broadcast (the prompt_id moves with the content), but
        each carries update=True after the first so downstream notifiers suppress
        it, and the web push fires only once."""
        with loaded_relay() as relay:
            frames = iter([
                "Rate limit exceeded\n  Build spinner |",
                "Rate limit exceeded\n  Build spinner /",
                "Rate limit exceeded\n  Build spinner -",
            ])
            broadcasts = []

            async def capture(message):
                broadcasts.append(message)

            with mock.patch.object(relay, "get_all_panes", return_value=([dict(self.BLOCKED_AGENT)], [])), \
                 mock.patch.object(relay, "read_pane", side_effect=lambda *a, **k: next(frames)), \
                 mock.patch.object(relay, "send_web_push", new=mock.AsyncMock()) as web_push, \
                 mock.patch.object(relay, "broadcast", side_effect=capture):
                await relay._poll_once()
                await relay._poll_once()
                await relay._poll_once()

        blocked = [m for m in broadcasts if m.get("type") == "blocked"]
        self.assertEqual(len(blocked), 3)
        self.assertEqual([m["update"] for m in blocked], [False, True, True])
        self.assertEqual(web_push.await_count, 1)

    async def test_new_block_after_pane_clears_is_not_an_update(self):
        """When a pane leaves `blocked` and later blocks again, the relay has
        forgotten the earlier prompt, so the next notification is a fresh block."""
        with loaded_relay() as relay:
            statuses = iter(["blocked", "working", "blocked"])

            def snapshot():
                return ([{**self.BLOCKED_AGENT, "status": next(statuses)}], [])

            broadcasts = []

            async def capture(message):
                broadcasts.append(message)

            with mock.patch.object(relay, "get_all_panes", side_effect=snapshot), \
                 mock.patch.object(relay, "read_pane", return_value="Approve this?"), \
                 mock.patch.object(relay, "send_web_push", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "broadcast", side_effect=capture):
                await relay._poll_once()
                await relay._poll_once()
                await relay._poll_once()

        blocked = [m for m in broadcasts if m.get("type") == "blocked"]
        self.assertEqual(len(blocked), 2)
        self.assertEqual([m["update"] for m in blocked], [False, False])


class RelaySubprocessConcurrencyTests(unittest.TestCase):
    def test_calls_to_the_same_remote_are_serialized(self):
        with loaded_relay() as relay:
            first_entered = threading.Event()
            second_started = threading.Event()
            second_entered = threading.Event()
            release_first = threading.Event()
            invocation_count = 0
            count_lock = threading.Lock()

            def fake_subprocess_run(command, **kwargs):
                nonlocal invocation_count
                with count_lock:
                    invocation_count += 1
                    invocation = invocation_count
                if invocation == 1:
                    first_entered.set()
                    if not release_first.wait(5):
                        raise AssertionError("test did not release the first subprocess")
                else:
                    second_entered.set()
                return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

            def run_second_call():
                second_started.set()
                return relay.run_herdr("pane", "read", "second", remote="same-host")

            with mock.patch.object(relay.subprocess, "run", side_effect=fake_subprocess_run):
                with ThreadPoolExecutor(max_workers=2) as executor:
                    first = executor.submit(
                        relay.run_herdr, "pane", "read", "first", remote="same-host"
                    )
                    self.assertTrue(first_entered.wait(2), "first subprocess did not start")
                    second = executor.submit(run_second_call)
                    self.assertTrue(second_started.wait(2), "second call did not start")
                    try:
                        self.assertFalse(
                            second_entered.wait(0.5),
                            "second subprocess entered before the first completed",
                        )
                    finally:
                        release_first.set()
                    self.assertEqual(first.result(timeout=2), "ok")
                    self.assertEqual(second.result(timeout=2), "ok")

            self.assertTrue(second_entered.is_set())
            self.assertEqual(invocation_count, 2)

    def test_other_remotes_and_local_calls_do_not_share_a_lock(self):
        with loaded_relay() as relay:
            entered = {
                "blocked-host": threading.Event(),
                "other-host": threading.Event(),
                "local": threading.Event(),
            }
            release_blocked = threading.Event()

            def command_target(command):
                if command[0] != "ssh":
                    return "local"
                # The SSH target sits directly after the shared option list, however long that
                # list is (it grew when multiplexing was added).
                return command[1 + len(relay.SSH_BASE_ARGS)]

            def fake_subprocess_run(command, **kwargs):
                target = command_target(command)
                entered[target].set()
                if target == "blocked-host" and not release_blocked.wait(5):
                    raise AssertionError("test did not release blocked-host")
                return subprocess.CompletedProcess(command, 0, stdout="ok\n", stderr="")

            with mock.patch.object(relay.subprocess, "run", side_effect=fake_subprocess_run):
                with ThreadPoolExecutor(max_workers=3) as executor:
                    blocked = executor.submit(
                        relay.run_herdr, "pane", "read", "one", remote="blocked-host"
                    )
                    self.assertTrue(
                        entered["blocked-host"].wait(2),
                        "blocked remote subprocess did not start",
                    )
                    other = executor.submit(
                        relay.run_herdr, "pane", "read", "two", remote="other-host"
                    )
                    local = executor.submit(relay.run_herdr, "pane", "read", "three")
                    try:
                        self.assertTrue(
                            entered["other-host"].wait(2),
                            "different remote was blocked by the first remote",
                        )
                        self.assertTrue(
                            entered["local"].wait(2),
                            "local execution was blocked by a remote",
                        )
                    finally:
                        release_blocked.set()
                    self.assertEqual(blocked.result(timeout=2), "ok")
                    self.assertEqual(other.result(timeout=2), "ok")
                    self.assertEqual(local.result(timeout=2), "ok")

    def test_a_slow_herdr_call_does_not_stall_the_event_loop(self):
        """The whole point of the worker threads: one slow call must not freeze the relay.

        Awaited inline, a poll tick holds the loop for as long as its herdr call takes -- locally
        a few ms, but an SSH read can run to the 15s timeout, and for that whole time no other
        client is served and no broadcast goes out.
        """
        with loaded_relay() as relay:
            def slow_subprocess_run(command, **kwargs):
                time.sleep(0.3)
                return subprocess.CompletedProcess(command, 0, stdout="{}", stderr="")

            async def scenario():
                ticks = 0

                async def ticker():
                    nonlocal ticks
                    while True:
                        await asyncio.sleep(0.005)
                        ticks += 1

                beat = asyncio.create_task(ticker())
                await asyncio.sleep(0)  # let the ticker reach its first await
                await relay._poll_once()
                beat.cancel()
                return ticks

            with mock.patch.object(relay.subprocess, "run", side_effect=slow_subprocess_run):
                ticks = asyncio.run(scenario())

            # 0.3s of subprocess against a 5ms tick. Inline it is exactly 0; off the loop it is
            # tens. Ten is far below the ~60 a healthy loop manages and far above a blocked one.
            self.assertGreater(
                ticks, 10, "the event loop was blocked for the length of the herdr call"
            )

    def test_no_blocking_call_is_awaited_inline_from_async_code(self):
        """Structural guard for the above, because the behavioural test only covers one path.

        Builds the call graph over the relay's own sync functions, seeds it with the primitives
        that actually block, then fails on any of them called straight from an `async def` body
        rather than through asyncio.to_thread. A new handler that forgets the wrapper is a silent
        regression -- everything still works, the relay just stops answering anyone else while it
        runs -- so it has to be caught here rather than in review.
        """
        seeds = {"subprocess.run", "subprocess.check_output", "time.sleep",
                 "zc.unregister_service"}
        tree = ast.parse(RELAY_PATH.read_text(encoding="utf-8"), str(RELAY_PATH))

        def called_names(node, unwrap_to_thread=False):
            """Call names directly in `node`, not descending into nested defs.

            With unwrap_to_thread, an asyncio.to_thread(fn, ...) contributes nothing for `fn`
            itself -- that is the whole point of the wrapper -- but its remaining arguments are
            still walked, so `to_thread(f, read_pane(x))` is not let through.
            """
            found, stack = [], list(ast.iter_child_nodes(node))
            while stack:
                current = stack.pop()
                if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if isinstance(current, ast.Call):
                    name = _dotted(current.func)
                    if unwrap_to_thread and name == "asyncio.to_thread":
                        stack.extend(current.args[1:] + current.keywords)
                        continue
                    if name:
                        found.append((name, current.lineno))
                stack.extend(ast.iter_child_nodes(current))
            return found

        sync = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
        asynchronous = {n.name: n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)}

        blocking = {name for name, node in sync.items()
                    if any(call in seeds for call, _ in called_names(node))}
        while True:
            grown = {name for name, node in sync.items()
                     if name not in blocking
                     and any(call in blocking for call, _ in called_names(node))}
            if not grown:
                break
            blocking |= grown

        # If this set ever empties the test has stopped testing anything -- a rename upstream
        # would silently make every assertion below vacuous.
        self.assertIn("run_herdr", blocking)
        self.assertIn("read_pane", blocking)
        self.assertIn("get_all_agents", blocking)
        self.assertIn("store_upload", blocking)
        self.assertIn("upload_ssh", blocking)
        self.assertIn("sweep_ended_uploads", blocking)
        self.assertIn("expire_uploads", blocking)

        offenders = [
            f"{RELAY_PATH.name}:{line} {call}() inside async def {holder}()"
            for holder, node in asynchronous.items()
            for call, line in called_names(node, unwrap_to_thread=True)
            if call in blocking or call in seeds
        ]
        self.assertEqual(offenders, [], "wrap these in asyncio.to_thread:\n  " + "\n  ".join(offenders))


def _dotted(node):
    """`a.b.c` for an attribute/name chain, else None."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None




UPLOAD_CHUNK = 256 * 1024


def upload_messages(upload_id, data, name="shot.png", pane_id="w1:p1", size=None):
    msgs = [{"type": "upload_start", "pane_id": pane_id, "upload_id": upload_id,
             "name": name, "size": len(data) if size is None else size}]
    for seq, start in enumerate(range(0, len(data), UPLOAD_CHUNK)):
        msgs.append({"type": "upload_chunk", "upload_id": upload_id, "seq": seq,
                     "data": base64.b64encode(data[start:start + UPLOAD_CHUNK]).decode()})
    msgs.append({"type": "upload_end", "upload_id": upload_id})
    return [json.dumps(m) for m in msgs]


class _LingeringWebSocket(_FakeWebSocket):
    """Holds the connection open for `linger` seconds after its last message, so a timer can fire."""

    def __init__(self, messages, linger):
        super().__init__(messages)
        self._linger = linger

    async def __anext__(self):
        try:
            return next(self._messages)
        except StopIteration:
            await asyncio.sleep(self._linger)
            raise StopAsyncIteration


class RelayUploadTests(unittest.TestCase):
    """The six upload messages, driven through handle_client the way a web client sends them."""

    PANE = "w1:p1"
    UPLOAD_ID = "upload-0001"

    def run_client(self, relay, messages, ws=None):
        ws = ws or _FakeWebSocket(messages)
        with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()):
            asyncio.run(relay.handle_client(ws))
        return [json.loads(m) for m in ws.sent]

    @contextmanager
    def relay_with_root(self):
        with loaded_relay() as relay, tempfile.TemporaryDirectory() as root:
            relay.UPLOAD_ROOT = root
            relay.known_panes.add(self.PANE)
            yield relay

    @staticmethod
    def results(sent):
        return [m for m in sent if m.get("type") == "upload_result"]

    def spool_files(self, relay):
        if not os.path.isdir(relay.UPLOAD_SPOOL_DIR):
            return []
        return os.listdir(relay.UPLOAD_SPOOL_DIR)

    def test_a_small_file_lands_and_the_result_names_its_path(self):
        data = b"\x89PNG small file"
        with self.relay_with_root() as relay:
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, data))

            acks = [m for m in sent if m.get("type") == "upload_ack"]
            self.assertEqual([a["received"] for a in acks], [0, len(data)])
            self.assertTrue(all(a["upload_id"] == self.UPLOAD_ID for a in acks))
            (result,) = self.results(sent)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["upload_id"], self.UPLOAD_ID)
            path = result["path"]
            self.assertEqual(Path(path).read_bytes(), data)
            self.assertTrue(os.path.realpath(path).startswith(os.path.realpath(relay.UPLOAD_ROOT) + os.sep))
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
            self.assertTrue(path.endswith("-shot.png"))

    def test_a_file_over_two_chunks_is_reassembled_in_order(self):
        data = os.urandom(300 * 1024)
        with self.relay_with_root() as relay:
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, data))

            acks = [m["received"] for m in sent if m.get("type") == "upload_ack"]
            self.assertEqual(acks, [0, UPLOAD_CHUNK, len(data)])
            (result,) = self.results(sent)
            self.assertTrue(result["ok"], result)
            self.assertEqual(Path(result["path"]).read_bytes(), data)

    def test_an_empty_file_lands(self):
        with self.relay_with_root() as relay:
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, b""))

            (result,) = self.results(sent)
            self.assertTrue(result["ok"], result)
            self.assertEqual(Path(result["path"]).read_bytes(), b"")

    def test_a_file_of_exactly_the_limit_lands_and_one_byte_more_is_refused(self):
        with self.relay_with_root() as relay:
            relay.UPLOAD_MAX_BYTES = 1000
            exact = self.results(self.run_client(relay, upload_messages(self.UPLOAD_ID, b"x" * 1000)))
            over = self.results(self.run_client(relay, upload_messages("upload-0002", b"x" * 1001)))

            self.assertTrue(exact[0]["ok"], exact)
            # Refused at upload_start. The chunks a careless client sends after it are refused
            # too, as belonging to no upload, and nothing lands.
            self.assertEqual(over[0], {"type": "upload_result", "upload_id": "upload-0002",
                                       "ok": False, "error": "file is over the 1000-byte limit"})
            self.assertFalse(any(r["ok"] for r in over))

    def test_more_bytes_than_declared_is_refused(self):
        with self.relay_with_root() as relay:
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, b"x" * 20, size=10))

            results = self.results(sent)
            self.assertFalse(results[0]["ok"], results)
            self.assertEqual(self.spool_files(relay), [])
            self.assertEqual(list(Path(relay.UPLOAD_ROOT).rglob("*")), [])

    def test_an_unknown_pane_is_refused(self):
        with self.relay_with_root() as relay, mock.patch.object(relay, "audit") as audit:
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, b"data", pane_id="w9:p9"))

            results = self.results(sent)
            self.assertFalse(results[0]["ok"])
            self.assertIn("w9:p9", results[0]["error"])
            audit.assert_not_called()

    def test_a_chunk_out_of_order_is_refused(self):
        with self.relay_with_root() as relay:
            messages = [
                json.dumps({"type": "upload_start", "pane_id": self.PANE,
                            "upload_id": self.UPLOAD_ID, "name": "a.txt", "size": 4}),
                json.dumps({"type": "upload_chunk", "upload_id": self.UPLOAD_ID, "seq": 1,
                            "data": base64.b64encode(b"data").decode()}),
            ]
            sent = self.run_client(relay, messages)

            (result,) = self.results(sent)
            self.assertFalse(result["ok"])
            self.assertEqual(self.spool_files(relay), [])

    def test_a_second_upload_while_one_runs_is_refused(self):
        with self.relay_with_root() as relay:
            first = upload_messages(self.UPLOAD_ID, b"first")
            second_start = upload_messages("upload-0002", b"second")[0]
            sent = self.run_client(relay, [first[0], second_start, *first[1:]])

            results = self.results(sent)
            self.assertEqual([(r["upload_id"], r["ok"]) for r in results],
                             [("upload-0002", False), (self.UPLOAD_ID, True)])
            self.assertEqual(Path(results[1]["path"]).read_bytes(), b"first")

    def test_uploads_off_refuses_and_advertises_nothing(self):
        with self.relay_with_root() as relay:
            relay.UPLOADS_ENABLED = False
            sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, b"data"))

            self.assertFalse(self.results(sent)[0]["ok"])
            self.assertEqual(relay.upload_advert(), {})
            self.assertEqual(list(Path(relay.UPLOAD_ROOT).rglob("*")), [])

    def test_a_closed_connection_deletes_its_spool(self):
        with self.relay_with_root() as relay:
            messages = upload_messages(self.UPLOAD_ID, os.urandom(300 * 1024))[:2]
            sent = self.run_client(relay, messages)

            self.assertEqual(self.results(sent), [])
            self.assertEqual(self.spool_files(relay), [])

    def test_cancel_deletes_the_spool(self):
        with self.relay_with_root() as relay:
            messages = upload_messages(self.UPLOAD_ID, os.urandom(300 * 1024))[:2]
            messages.append(json.dumps({"type": "upload_cancel", "upload_id": self.UPLOAD_ID}))
            ws = _LingeringWebSocket(messages, linger=0.05)
            spool_during = []

            async def watch():
                await asyncio.sleep(0.03)
                spool_during.extend(self.spool_files(relay))

            async def drive():
                with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()):
                    await asyncio.gather(relay.handle_client(ws), watch())

            asyncio.run(drive())
            self.assertEqual(spool_during, [])
            self.assertEqual(self.results([json.loads(m) for m in ws.sent]), [])

    def test_an_idle_upload_times_out_and_its_spool_goes(self):
        with self.relay_with_root() as relay:
            relay.UPLOAD_IDLE_SECONDS = 0.05
            messages = upload_messages(self.UPLOAD_ID, b"data")[:1]
            ws = _LingeringWebSocket(messages, linger=0.3)
            sent = self.run_client(relay, messages, ws=ws)

            (result,) = self.results(sent)
            self.assertEqual(result, {"type": "upload_result", "upload_id": self.UPLOAD_ID,
                                      "ok": False, "error": "upload timed out"})
            self.assertEqual(self.spool_files(relay), [])

    def test_a_remote_pane_pipes_the_bytes_over_ssh(self):
        data = os.urandom(1000)
        printed = "/home/u/.cache/herdr-remote/uploads/p-0123456789abcdef/x-shot.png"
        captured = {}

        def fake_run(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["stdin"] = kwargs["stdin"].read()
            return subprocess.CompletedProcess(cmd, 0, stdout=(printed + "\n").encode(), stderr=b"")

        with self.relay_with_root() as relay:
            relay.pane_remote_map[self.PANE] = "user@box"
            with mock.patch.object(relay.subprocess, "run", side_effect=fake_run):
                sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, data))

            (result,) = self.results(sent)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["path"], printed)
            cmd = captured["cmd"]
            self.assertEqual(cmd[:-1], ["ssh", *relay.SSH_BASE_ARGS, "user@box"])
            self.assertTrue(cmd[-1].startswith("sh -c '"), cmd[-1])
            self.assertTrue(cmd[-1].endswith("'"), cmd[-1])
            self.assertEqual(captured["stdin"], data)
            self.assertEqual(self.spool_files(relay), [])
            self.assertEqual(list(Path(relay.UPLOAD_ROOT).rglob("*")), [])
            self.assertEqual(relay.upload_ledger[0]["host"], "user@box")
            self.assertEqual(relay.upload_ledger[0]["remote"], "user@box")

    def test_a_failed_remote_write_is_refused_without_leaking_detail(self):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"mkdir: /secret: denied")

        with self.relay_with_root() as relay:
            relay.pane_remote_map[self.PANE] = "user@box"
            with mock.patch.object(relay.subprocess, "run", side_effect=fake_run):
                sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, b"data"))

            (result,) = self.results(sent)
            self.assertFalse(result["ok"])
            self.assertNotIn("secret", result["error"])
            self.assertEqual(self.spool_files(relay), [])
            self.assertEqual(relay.upload_ledger, [])

    def test_a_finished_upload_is_audited_and_recorded(self):
        with self.relay_with_root() as relay, mock.patch.object(relay, "audit") as audit:
            relay.pane_refs_by_host["local"] = (None, {self.PANE: "id:abc"})
            sent = self.run_client(relay, upload_messages(
                self.UPLOAD_ID, b"data", name="Screenshot_20261020-101500.png"))

            (result,) = self.results(sent)
            audit.assert_called_once()
            args = audit.call_args.args
            self.assertEqual(args[0], "upload")
            self.assertEqual(args[3], self.PANE)
            # audit() keeps the first 120 characters of the detail, so the path has to lead it:
            # behind the name, an ordinary screenshot's path was cut off the end of the line.
            self.assertTrue(args[4].startswith(f"path={result['path']!r}"), args[4])
            (entry,) = relay.upload_ledger
            self.assertEqual(entry["host"], "local")
            self.assertIsNone(entry["remote"])
            self.assertEqual(entry["pane_id"], self.PANE)
            self.assertEqual(entry["ref"], "id:abc")
            self.assertEqual(entry["path"], result["path"])
            self.assertTrue(relay.uploads.valid_entry(entry))
            self.assertEqual(relay.uploads.load_ledger(relay.UPLOAD_LEDGER_FILE), [entry])

    def test_a_spool_deleted_between_chunks_refuses_the_next_chunk(self):
        # A second relay on the same HERDR_LOG_DIR empties the spool when it starts. Appending must
        # not create the file again, or the later chunks alone would land as the whole file.
        data = os.urandom(300 * 1024)
        with self.relay_with_root() as relay:
            append = relay.append_upload_spool
            calls = []

            def delete_before_second(path, chunk):
                calls.append(path)
                if len(calls) == 2:
                    os.remove(path)
                append(path, chunk)

            with mock.patch.object(relay, "append_upload_spool", side_effect=delete_before_second):
                sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, data))

            results = self.results(sent)
            self.assertFalse(results[0]["ok"], results)
            self.assertFalse(any(r["ok"] for r in results), results)
            self.assertEqual(list(Path(relay.UPLOAD_ROOT).rglob("*")), [])
            self.assertEqual(relay.upload_ledger, [])

    def test_the_spool_opens_in_binary_mode_where_the_platform_has_one(self):
        # Without O_BINARY a Windows relay writes every \n as \r\n, and the size check then
        # refuses almost every binary file as "upload incomplete".
        fake_binary = 0x40000000
        real_open = os.open
        flags_seen = []

        def recording_open(path, flags, *args):
            flags_seen.append(flags)
            return real_open(path, flags & ~fake_binary, *args)

        with self.relay_with_root() as relay:
            path = relay.create_upload_spool()
            with mock.patch.object(relay.os, "O_BINARY", fake_binary, create=True), \
                 mock.patch.object(relay.os, "open", side_effect=recording_open):
                relay.append_upload_spool(path, b"a\nb")

            self.assertEqual(Path(path).read_bytes(), b"a\nb")
            (flags,) = flags_seen
            self.assertTrue(flags & fake_binary, hex(flags))

    def test_a_spool_whose_size_differs_from_the_declared_size_is_refused(self):
        data = b"0123456789"
        with self.relay_with_root() as relay, mock.patch.object(relay, "audit") as audit:
            append = relay.append_upload_spool

            def append_then_truncate(path, chunk):
                append(path, chunk)
                os.truncate(path, 4)

            with mock.patch.object(relay, "append_upload_spool", side_effect=append_then_truncate):
                sent = self.run_client(relay, upload_messages(self.UPLOAD_ID, data))

            (result,) = self.results(sent)
            self.assertEqual(result, {"type": "upload_result", "upload_id": self.UPLOAD_ID,
                                      "ok": False, "error": "upload incomplete"})
            self.assertEqual(list(Path(relay.UPLOAD_ROOT).rglob("*")), [])
            self.assertEqual(relay.upload_ledger, [])
            self.assertEqual(self.spool_files(relay), [])
            audit.assert_not_called()

    def test_the_snapshot_advertises_the_limit(self):
        with loaded_relay() as relay:
            ws = _FakeWebSocket([])
            with mock.patch.object(relay, "sessions_message", return_value={"type": "sessions"}), \
                 mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                 mock.patch.object(relay, "refresh_spaces", return_value={"workspaces": [], "tabs": []}):
                asyncio.run(relay.send_current_snapshot(ws))

            (agents,) = [json.loads(m) for m in ws.sent if json.loads(m).get("type") == "agents"]
            self.assertEqual(agents["upload_max_bytes"], relay.UPLOAD_MAX_BYTES)

    def test_a_failed_pane_list_marks_the_host_not_ok(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=""):
                relay.list_panes_from_host()
            self.assertIs(relay.pane_list_ok["local"], False)
            empty = json.dumps({"result": {"panes": []}})
            with mock.patch.object(relay, "run_herdr", return_value=empty):
                relay.list_panes_from_host()
            self.assertIs(relay.pane_list_ok["local"], True)

    def test_a_herdr_error_reply_marks_the_host_not_ok(self):
        # herdr prints its errors to stdout as JSON and exits 1, and run_herdr returns stdout
        # whatever the exit code. Read as a pane list, that reply would say "no panes".
        error = json.dumps({"error": {"code": "x", "message": "y"}})
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=error):
                self.assertEqual(relay.list_panes_from_host(), ([], []))
            self.assertIs(relay.pane_list_ok["local"], False)


class RelayUploadConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    """Placing a file holds a thread of the executor the poll and every keystroke also use.

    One upload per connection caps one client; nothing caps connections, and the remote branch
    holds its thread for up to UPLOAD_SSH_TIMEOUT.
    """

    async def test_no_more_files_are_placed_at_once_than_there_are_slots(self):
        with loaded_relay() as relay:
            relay.known_panes.add("w1:p1")
            live = 0
            peak = 0
            started = asyncio.Event()
            release = threading.Event()
            loop = asyncio.get_running_loop()

            def slow_store(spool_path, pane_id, name):
                nonlocal live, peak
                live += 1
                peak = max(peak, live)
                loop.call_soon_threadsafe(started.set)
                # Blocking on purpose: this runs in a worker thread, as store_upload does.
                release.wait(timeout=5)
                live -= 1
                return "/tmp/upload"

            with mock.patch.object(relay, "store_upload", side_effect=slow_store), \
                 mock.patch.object(relay, "spool_size", return_value=1), \
                 mock.patch.object(relay, "create_upload_spool", return_value="/tmp/spool"), \
                 mock.patch.object(relay, "append_upload_spool"), \
                 mock.patch.object(relay, "delete_upload_spool"), \
                 mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()):
                clients = [_FakeWebSocket(upload_messages(f"upload-{i:04d}", b"x"))
                           for i in range(relay.UPLOAD_STORE_SLOTS + 2)]
                tasks = [asyncio.create_task(relay.handle_client(ws)) for ws in clients]
                await asyncio.wait_for(started.wait(), timeout=5)
                await asyncio.sleep(0.2)
                self.assertLessEqual(peak, relay.UPLOAD_STORE_SLOTS)
                release.set()
                await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

            results = [json.loads(m) for ws in clients for m in ws.sent
                       if json.loads(m).get("type") == "upload_result"]
            # Every one of them still lands: a slot queues an upload, it does not refuse it.
            self.assertEqual(len(results), len(clients))
            self.assertTrue(all(r["ok"] for r in results), results)
            self.assertLessEqual(peak, relay.UPLOAD_STORE_SLOTS)


class RelayUploadSweepTests(unittest.TestCase):
    """Rule 1 (the conversation ended) and rule 2 (the TTL) of the upload sweep, driven by hand.

    Each test seeds the ledger and real folders under a temp UPLOAD_ROOT, then sets what a poll
    would have recorded -- pane_list_ok and pane_refs_by_host -- before calling the sweep.
    """

    PANE = "w1:p1"
    REF = "id:abc"

    @contextmanager
    def relay_with_root(self):
        with loaded_relay() as relay, tempfile.TemporaryDirectory() as root:
            relay.UPLOAD_ROOT = root
            yield relay

    def seed(self, relay, pane_id=PANE, ref=REF, host="local", session=None, at=None):
        """One ledger entry, and its folder on disk when the host is local."""
        folder = relay.uploads.folder_for_key(pane_id, ref)
        remote = None if host == "local" else host
        if remote is None:
            os.makedirs(os.path.join(relay.UPLOAD_ROOT, folder), exist_ok=True)
            Path(relay.UPLOAD_ROOT, folder, "a1b2c3d4-shot.png").write_bytes(b"x")
        entry = {"host": host, "remote": remote, "session": session, "pane_id": pane_id,
                 "folder": folder, "ref": ref, "path": f"/x/{folder}/a1b2c3d4-shot.png",
                 "at": time.time() if at is None else at}
        relay.upload_ledger.append(entry)
        return entry

    @staticmethod
    def poll_saw(relay, host, live, ok=True):
        relay.pane_list_ok[host] = ok
        relay.pane_refs_by_host[host] = (relay.active_session_for(None if host == "local" else host),
                                         dict(live))

    def folder_exists(self, relay, entry):
        return os.path.isdir(os.path.join(relay.UPLOAD_ROOT, entry["folder"]))

    def test_a_closed_pane_loses_its_folder(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay)
            self.poll_saw(relay, "local", {})
            relay.sweep_ended_uploads()
            self.assertFalse(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [])
            self.assertEqual(relay.uploads.load_ledger(relay.UPLOAD_LEDGER_FILE), [])

    def test_a_live_conversation_keeps_its_folder(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay)
            self.poll_saw(relay, "local", {self.PANE: self.REF})
            relay.sweep_ended_uploads()
            self.assertTrue(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [entry])

    def test_a_new_conversation_in_the_same_pane_ends_the_old_one(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay)
            self.poll_saw(relay, "local", {self.PANE: "id:other"})
            relay.sweep_ended_uploads()
            self.assertFalse(self.folder_exists(relay, entry))

    def test_a_failed_pane_list_deletes_nothing(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay)
            self.poll_saw(relay, "local", {}, ok=False)
            relay.sweep_ended_uploads(force=True)
            self.assertTrue(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [entry])

    def test_an_unrecorded_folder_survives(self):
        with self.relay_with_root() as relay:
            stray = os.path.join(relay.UPLOAD_ROOT, "s-" + "0" * 16)
            os.makedirs(stray)
            self.poll_saw(relay, "local", {})
            relay.sweep_ended_uploads(force=True)
            self.assertTrue(os.path.isdir(stray))

    def test_an_entry_from_another_herdr_session_survives(self):
        with self.relay_with_root() as relay:
            relay.ACTIVE_SESSIONS[None] = "personal"
            self.assertEqual(relay.active_session_for(None), "personal")
            entry = self.seed(relay, session="work")
            self.poll_saw(relay, "local", {})
            relay.sweep_ended_uploads(force=True)
            self.assertTrue(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [entry])

    def test_a_folder_another_live_entry_uses_is_kept(self):
        # Two herdr sessions can both hold a pane w1:p1 with no ref, and folder_for names both
        # folders after the pane id alone, so they are one folder on disk.
        with self.relay_with_root() as relay:
            relay.ACTIVE_SESSIONS[None] = "personal"
            ended = self.seed(relay, ref=None, session="personal")
            other = self.seed(relay, ref=None, session="work")
            self.assertEqual(ended["folder"], other["folder"])
            self.poll_saw(relay, "local", {})
            relay.sweep_ended_uploads()
            self.assertTrue(self.folder_exists(relay, other))
            self.assertEqual(relay.upload_ledger, [other])

    def test_nothing_runs_again_until_the_panes_change(self):
        with self.relay_with_root() as relay:
            self.seed(relay, pane_id="w1:p9")
            self.poll_saw(relay, "local", {self.PANE: self.REF})
            calls = []
            with mock.patch.object(relay.uploads, "delete_local_folders",
                                   side_effect=lambda root, folders: calls.append(folders)):
                relay.sweep_ended_uploads()
                self.seed(relay, pane_id="w1:p8", ref="id:p8")
                relay.sweep_ended_uploads()
                self.assertEqual(len(calls), 1)
                # The hourly force is what catches an entry the unchanged live set never revisits.
                relay.sweep_ended_uploads(force=True)
                self.assertEqual(len(calls), 2)

    def test_panes_closed_while_the_relay_was_down_are_swept_on_the_first_good_poll(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay)
            relay.uploads.save_ledger(relay.UPLOAD_LEDGER_FILE, list(relay.upload_ledger))
            relay.upload_ledger[:] = relay.uploads.load_ledger(relay.UPLOAD_LEDGER_FILE)
            self.assertEqual(relay.upload_ledger, [entry])
            self.poll_saw(relay, "local", {})
            relay.sweep_ended_uploads()
            self.assertFalse(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [])

    def test_a_remote_host_deletes_over_ssh(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay, host="user@box")
            self.poll_saw(relay, "user@box", {})
            with mock.patch.object(relay, "upload_ssh", return_value=(0, b"")) as ssh:
                relay.sweep_ended_uploads()
            ssh.assert_called_once()
            remote, script = ssh.call_args.args[:2]
            self.assertEqual(remote, "user@box")
            self.assertIn(entry["folder"], script)
            self.assertIn("rm -rf", script)
            self.assertEqual(relay.upload_ledger, [])

    def test_a_failed_remote_delete_keeps_the_entries_for_the_next_run(self):
        with self.relay_with_root() as relay:
            entry = self.seed(relay, host="user@box")
            self.poll_saw(relay, "user@box", {})
            for outcome in ({"return_value": (255, b"")}, {"side_effect": OSError("no ssh")},
                            {"side_effect": subprocess.TimeoutExpired("ssh", 1)}):
                with mock.patch.object(relay, "upload_ssh", **outcome):
                    relay.sweep_ended_uploads(force=True)
                self.assertEqual(relay.upload_ledger, [entry])
            with mock.patch.object(relay, "upload_ssh", return_value=(0, b"")):
                relay.sweep_ended_uploads(force=True)
            self.assertEqual(relay.upload_ledger, [])

    def test_a_pane_id_on_two_hosts_is_judged_per_host(self):
        # Every herdr numbers its own panes, so w1:p1 exists on both. Here it is still running on
        # this host and has closed on the remote one: only the remote entry may end.
        with self.relay_with_root() as relay:
            local = self.seed(relay, host="local")
            remote = self.seed(relay, host="user@box")
            self.poll_saw(relay, "local", {self.PANE: self.REF})
            self.poll_saw(relay, "user@box", {})
            with mock.patch.object(relay, "upload_ssh", return_value=(0, b"")) as ssh:
                relay.sweep_ended_uploads()
            ssh.assert_called_once()
            self.assertEqual(ssh.call_args.args[0], "user@box")
            self.assertTrue(self.folder_exists(relay, local))
            self.assertEqual(relay.upload_ledger, [local])
            self.assertNotIn(remote, relay.upload_ledger)

    def test_a_good_pane_list_records_every_pane_and_its_ref_per_host(self):
        listing = json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle",
             "agent_session": {"kind": "id", "value": "abc", "agent": "claude"}},
            {"pane_id": "w1:p2", "agent": "claude", "agent_status": "idle"},
            {"pane_id": "w1:p3"},
        ]}})
        with loaded_relay() as relay, \
             mock.patch.object(relay, "get_workspace_labels", return_value={}), \
             mock.patch.object(relay, "get_agent_names", return_value={}):
            with mock.patch.object(relay, "run_herdr", return_value=listing):
                relay.list_panes_from_host(remote="user@box")
            expected = {"w1:p1": "id:abc", "w1:p2": None, "w1:p3": None}
            self.assertEqual(relay.live_upload_refs("user@box"), expected)
            self.assertEqual(relay.live_upload_refs("local"), {})
            with mock.patch.object(relay, "run_herdr", return_value=""):
                relay.list_panes_from_host(remote="user@box")
            self.assertEqual(relay.live_upload_refs("user@box"), expected)

    def test_store_upload_names_the_folder_from_the_per_host_ref(self):
        with self.relay_with_root() as relay:
            relay.pane_refs_by_host["local"] = (None, {self.PANE: self.REF})
            spool = os.path.join(relay.UPLOAD_ROOT, "spool.part")
            Path(spool).write_bytes(b"x")
            relay.store_upload(spool, self.PANE, "shot.png")
            (entry,) = relay.upload_ledger
            self.assertEqual(entry["ref"], self.REF)
            self.assertEqual(entry["folder"], relay.uploads.folder_for_key(self.PANE, self.REF))

    def test_expire_drops_entries_whose_folder_is_gone(self):
        with self.relay_with_root() as relay:
            kept = self.seed(relay, pane_id="w1:p1", ref=None)
            gone = self.seed(relay, pane_id="w1:p2", ref=None)
            shutil.rmtree(os.path.join(relay.UPLOAD_ROOT, gone["folder"]))
            relay.expire_uploads()
            self.assertEqual(relay.upload_ledger, [kept])
            self.assertEqual(relay.uploads.load_ledger(relay.UPLOAD_LEDGER_FILE), [kept])

    def test_expire_drops_entries_past_the_ttl_and_their_files(self):
        with self.relay_with_root() as relay:
            old_at = time.time() - relay.UPLOAD_TTL_HOURS * 3600 - 60
            old = self.seed(relay, pane_id="w1:p1", ref=None, at=old_at)
            fresh = self.seed(relay, pane_id="w1:p2", ref=None)
            old_file = os.path.join(relay.UPLOAD_ROOT, old["folder"], "a1b2c3d4-shot.png")
            os.utime(old_file, (old_at, old_at))
            relay.expire_uploads()
            self.assertFalse(self.folder_exists(relay, old))
            self.assertEqual(relay.upload_ledger, [fresh])

    def test_expire_runs_the_ttl_script_on_every_remote(self):
        with self.relay_with_root() as relay:
            relay.REMOTES = ["user@box", "user@other"]
            relay.pane_list_ok.update({"user@box": True, "user@other": True})
            with mock.patch.object(relay, "upload_ssh", side_effect=[OSError("down"), (0, b"")]) as ssh:
                relay.expire_uploads()
            self.assertEqual([c.args[0] for c in ssh.call_args_list], ["user@box", "user@other"])
            self.assertIn(f"-mmin +{int(relay.UPLOAD_TTL_HOURS * 60)}", ssh.call_args.args[1])

    def test_expire_skips_a_remote_whose_last_pane_list_was_not_good(self):
        with self.relay_with_root() as relay:
            relay.REMOTES = ["user@good", "user@failed", "user@unread"]
            relay.pane_list_ok.update({"user@good": True, "user@failed": False})
            with mock.patch.object(relay, "upload_ssh", return_value=(0, b"")) as ssh:
                relay.expire_uploads()
            self.assertEqual([c.args[0] for c in ssh.call_args_list], ["user@good"])

    def test_the_sweep_scripts_get_a_short_ssh_timeout(self):
        timeouts = []

        def fake_run(cmd, **kwargs):
            timeouts.append(kwargs["timeout"])
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

        with self.relay_with_root() as relay:
            relay.REMOTES = ["user@box"]
            self.seed(relay, host="user@box")
            self.poll_saw(relay, "user@box", {})
            with mock.patch.object(relay.subprocess, "run", side_effect=fake_run):
                relay.sweep_ended_uploads()
                relay.expire_uploads()
            self.assertEqual(relay.UPLOAD_SWEEP_SSH_TIMEOUT, 15)
            self.assertEqual(timeouts, [relay.UPLOAD_SWEEP_SSH_TIMEOUT] * 2)

    def run_polls(self, relay, count):
        with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
             mock.patch.object(relay, "probe_idle_questions", return_value={}), \
             mock.patch.object(relay, "refresh_spaces", return_value={"workspaces": [], "tabs": []}), \
             mock.patch.object(relay, "broadcast", new=mock.AsyncMock()), \
             mock.patch.object(relay, "sweep_ended_uploads") as sweep, \
             mock.patch.object(relay, "expire_uploads") as expire:
            for _ in range(count):
                asyncio.run(relay._poll_once())
        return sweep, expire

    def test_the_poll_sweeps_every_time_and_expires_on_the_first_poll(self):
        with self.relay_with_root() as relay:
            sweep, expire = self.run_polls(relay, 2)
            self.assertEqual([c.kwargs for c in sweep.call_args_list],
                             [{"force": True}, {"force": False}])
            expire.assert_called_once_with()

    def test_the_poll_expires_again_after_an_hour(self):
        with self.relay_with_root() as relay:
            self.run_polls(relay, 1)
            relay._upload_expired_at -= relay.UPLOAD_EXPIRE_INTERVAL
            sweep, expire = self.run_polls(relay, 1)
            expire.assert_called_once_with()
            sweep.assert_called_once_with(force=True)

    def test_the_first_poll_empties_the_spool(self):
        with self.relay_with_root() as relay:
            os.makedirs(relay.UPLOAD_SPOOL_DIR, exist_ok=True)
            Path(relay.UPLOAD_SPOOL_DIR, "left-over.part").write_bytes(b"x")
            self.run_polls(relay, 1)
            self.assertEqual(os.listdir(relay.UPLOAD_SPOOL_DIR), [])
            Path(relay.UPLOAD_SPOOL_DIR, "in-flight.part").write_bytes(b"x")
            self.run_polls(relay, 1)
            self.assertEqual(os.listdir(relay.UPLOAD_SPOOL_DIR), ["in-flight.part"])

    def test_nothing_runs_when_uploads_are_off(self):
        with self.relay_with_root() as relay:
            relay.UPLOADS_ENABLED = False
            os.makedirs(relay.UPLOAD_SPOOL_DIR, exist_ok=True)
            Path(relay.UPLOAD_SPOOL_DIR, "left-over.part").write_bytes(b"x")
            sweep, expire = self.run_polls(relay, 1)
            sweep.assert_not_called()
            expire.assert_not_called()
            self.assertEqual(os.listdir(relay.UPLOAD_SPOOL_DIR), ["left-over.part"])

    def test_a_switch_during_the_pane_list_spares_the_new_sessions_uploads(self):
        # The read starts under session A and a session_switch to B lands while it is in its
        # worker thread. Judged against A's pane list, B's entry for w1:p5 would look closed.
        listing = json.dumps({"result": {"panes": [
            {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle"}]}})
        with self.relay_with_root() as relay:
            relay.ACTIVE_SESSIONS[None] = "A"
            entry = self.seed(relay, pane_id="w1:p5", session="B")

            def switch_mid_read(*args, **kwargs):
                relay.ACTIVE_SESSIONS[None] = "B"
                relay.POLL_GENERATION += 1
                return listing

            with mock.patch.object(relay, "run_herdr", side_effect=switch_mid_read), \
                 mock.patch.object(relay, "get_workspace_labels", return_value={}), \
                 mock.patch.object(relay, "get_agent_names", return_value={}), \
                 mock.patch.object(relay, "probe_idle_questions", return_value={}), \
                 mock.patch.object(relay, "refresh_spaces", return_value={"workspaces": [], "tabs": []}), \
                 mock.patch.object(relay, "broadcast", new=mock.AsyncMock()):
                asyncio.run(relay._poll_once())
                relay.sweep_ended_uploads(force=True)
            self.assertTrue(self.folder_exists(relay, entry))
            self.assertEqual(relay.upload_ledger, [entry])
            self.assertNotIn("local", relay.pane_refs_by_host)

    def test_the_sweep_judges_entries_by_the_session_the_read_was_made_under(self):
        with self.relay_with_root() as relay:
            relay.ACTIVE_SESSIONS[None] = "B"
            under_a = self.seed(relay, pane_id="w1:p1", ref="id:a", session="A")
            under_b = self.seed(relay, pane_id="w1:p2", ref="id:b", session="B")
            relay.pane_list_ok["local"] = True
            relay.pane_refs_by_host["local"] = ("A", {})
            relay.sweep_ended_uploads()
            self.assertFalse(self.folder_exists(relay, under_a))
            self.assertTrue(self.folder_exists(relay, under_b))
            self.assertEqual(relay.upload_ledger, [under_b])

    def test_store_upload_records_the_session_of_the_read(self):
        with self.relay_with_root() as relay:
            relay.ACTIVE_SESSIONS[None] = "personal"
            relay.pane_refs_by_host["local"] = ("work", {self.PANE: self.REF})
            spool = os.path.join(relay.UPLOAD_ROOT, "spool.part")
            Path(spool).write_bytes(b"x")
            relay.store_upload(spool, self.PANE, "shot.png")
            (entry,) = relay.upload_ledger
            self.assertEqual(entry["session"], "work")

    def test_a_poll_a_switch_overtook_sweeps_nothing_and_claims_no_hour(self):
        with self.relay_with_root() as relay:
            def switch(_message):
                relay.POLL_GENERATION += 1

            with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                 mock.patch.object(relay, "probe_idle_questions", return_value={}), \
                 mock.patch.object(relay, "refresh_spaces", return_value={"workspaces": [], "tabs": []}), \
                 mock.patch.object(relay, "broadcast", new=mock.AsyncMock(side_effect=switch)), \
                 mock.patch.object(relay, "sweep_ended_uploads") as sweep, \
                 mock.patch.object(relay, "expire_uploads") as expire:
                asyncio.run(relay._poll_once())
            sweep.assert_not_called()
            expire.assert_not_called()
            sweep, expire = self.run_polls(relay, 1)
            sweep.assert_called_once_with(force=True)
            expire.assert_called_once_with()

    def test_the_sweep_runs_after_the_snapshot_is_sent(self):
        with self.relay_with_root() as relay:
            order = []
            with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                 mock.patch.object(relay, "probe_idle_questions", return_value={}), \
                 mock.patch.object(relay, "refresh_spaces", return_value={"workspaces": [], "tabs": []}), \
                 mock.patch.object(relay, "broadcast",
                                   new=mock.AsyncMock(side_effect=lambda m: order.append(m["type"]))), \
                 mock.patch.object(relay, "sweep_ended_uploads",
                                   side_effect=lambda force: order.append("sweep")), \
                 mock.patch.object(relay, "expire_uploads", side_effect=lambda: order.append("expire")):
                asyncio.run(relay._poll_once())
            self.assertEqual(order, ["agents", "sweep", "expire"])

    def test_a_sweep_error_does_not_escape_into_the_poll(self):
        with self.relay_with_root() as relay:
            self.seed(relay)
            self.poll_saw(relay, "local", {})
            with mock.patch.object(relay.uploads, "delete_local_folders",
                                   side_effect=PermissionError("denied")), \
                 mock.patch.object(relay.uploads, "expire_local", side_effect=OSError("denied")):
                relay.sweep_ended_uploads()
                relay.expire_uploads()


class RelayPaneReadSourceTests(unittest.TestCase):
    """Reads the relay makes on a timer must never harvest an agent's scrollback.

    A `recent` read in text format walks the agent's own mouse-scroll interface: measured on herdr
    0.8.0 at 6.2s for 200 lines, only while the agent is idle, and it scrolls the operator's
    terminal. read_pane runs on every poll tick for every blocked pane.
    """

    def test_prompt_reads_use_the_rendered_viewport(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value="a question") as run:
                relay.read_pane("w0:p1")
            self.assertEqual(
                run.call_args.args,
                ("pane", "read", "w0:p1", "--lines", "100", "--source", "visible"),
            )

    def test_client_read_picks_its_own_source_and_is_clamped_to_herdrs_ceiling(self):
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "read_pane", "pane_id": pane_id,
                # `recent_unwrapped` is the socket spelling; the CLI wants the hyphen.
                "lines": 9000, "source": "recent_unwrapped", "format": "ansi",
            })])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "run_herdr", return_value="output") as run:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(
                run.call_args.args,
                ("pane", "read", pane_id, "--lines", str(relay.MAX_READ_LINES),
                 "--source", "recent-unwrapped", "--format", "ansi"),
            )

    def test_client_read_refuses_an_unknown_source(self):
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({
                "type": "read_pane", "pane_id": pane_id, "source": "scrollback",
            })])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "run_herdr") as run:
                asyncio.run(relay.handle_client(ws))
            run.assert_not_called()
            self.assertEqual(
                json.loads(ws.sent[0]),
                {"type": "error", "message": "invalid pane read source"},
            )


class RelayAgentListingFormatTests(unittest.TestCase):
    """How a pane becomes an agent, across the two `pane list` shapes herdr ships.

    Older herdr puts the harness on the top-level `agent` key (`effective_agent_label`:
    hook authority, else the process it detected). A session-only report — the shape
    herdr 0.9.3+ returns when that label is absent, as with a hermes pane screen
    detection missed — omits the key and leaves the name on `agent_session.agent`.
    A shell has neither. The session ref is kept only when it does not name a
    different harness than the one herdr detected.
    """

    @staticmethod
    def _pane(**overrides):
        pane = {
            "pane_id": "w7:p1",
            "agent_status": "idle",
            "cwd": "/home/dev/app",
            "workspace_id": "w7",
            "tab_id": "w7:t1",
        }
        pane.update(overrides)
        return pane

    def _list(self, relay, panes):
        raw = json.dumps({"result": {"panes": panes}})
        with mock.patch.object(relay, "run_herdr", return_value=raw):
            return relay.list_panes_from_host()

    def test_old_format_lists_the_top_level_harness_and_keeps_a_matching_session(self):
        pane = self._pane(
            agent="claude",
            agent_status="working",
            terminal_title_stripped="Claude Code",
            agent_session={"agent": "claude", "kind": "id", "value": "abc-123",
                           "source": "herdr:claude"},
        )
        with loaded_relay() as relay:
            agents, shells = self._list(relay, [pane])
        self.assertEqual(shells, [])
        self.assertEqual(len(agents), 1)
        self.assertEqual(agents[0]["agent"], "claude")
        self.assertEqual(agents[0]["status"], "working")
        # The harness banner is not activity. The resolved name is what strips it.
        self.assertEqual(agents[0]["title"], "")
        self.assertTrue(agents[0]["has_session"])
        self.assertEqual(relay.pane_session_map["w7:p1"]["value"], "abc-123")
        self.assertEqual(relay.live_upload_refs("local")["w7:p1"], "id:abc-123")

    def test_new_format_lists_the_session_harness_when_the_top_level_key_is_absent(self):
        """herdr 0.9.3+ pane list for a session-only agent: no top-level `agent`."""
        pane = self._pane(
            agent_status="unknown",
            cwd="/home/dev/hermes",
            terminal_title_stripped="Hermes",
            agent_session={"agent": "hermes", "kind": "id", "value": "sess-1",
                           "source": "herdr:hermes"},
        )
        with loaded_relay() as relay:
            agents, shells = self._list(relay, [pane])
        self.assertEqual(shells, [])
        self.assertEqual([a["pane_id"] for a in agents], ["w7:p1"])
        self.assertEqual(agents[0]["agent"], "hermes")
        self.assertEqual(agents[0]["status"], "unknown")
        self.assertEqual(agents[0]["project"], "hermes")
        # Same banner rule as the old format, using the name that lived on the session.
        self.assertEqual(agents[0]["title"], "")
        self.assertTrue(agents[0]["has_session"])
        self.assertEqual(relay.pane_session_map["w7:p1"],
                         {"agent": "hermes", "kind": "id", "value": "sess-1",
                          "source": "herdr:hermes"})
        self.assertEqual(relay.live_upload_refs("local")["w7:p1"], "id:sess-1")

    def test_an_explicit_null_agent_uses_the_session_the_same_way(self):
        pane = self._pane(
            agent=None,
            agent_session={"agent": "codex", "kind": "path", "value": "/tmp/rollout.jsonl"},
        )
        with loaded_relay() as relay:
            agents, _shells = self._list(relay, [pane])
        self.assertEqual(agents[0]["agent"], "codex")
        self.assertTrue(agents[0]["has_session"])
        self.assertEqual(relay.live_upload_refs("local")["w7:p1"], "path:/tmp/rollout.jsonl")

    def test_a_detected_harness_wins_over_a_stale_session(self):
        """herdr keeps the last session across a swap. The detected name is the live one."""
        pane = self._pane(
            agent="pi",
            agent_session={"agent": "claude", "kind": "id", "value": "old-claude"},
        )
        with loaded_relay() as relay:
            agents, _shells = self._list(relay, [pane])
        self.assertEqual(agents[0]["agent"], "pi")
        self.assertFalse(agents[0]["has_session"])
        self.assertNotIn("w7:p1", relay.pane_session_map)
        self.assertIsNone(relay.live_upload_refs("local")["w7:p1"])

    def test_a_session_that_names_no_harness_stays_trusted_on_the_old_format(self):
        """Older herdr omitted `agent` inside `agent_session`. The ref is still the pane's."""
        pane = self._pane(
            agent="claude",
            agent_session={"kind": "id", "value": "abc-123"},
        )
        with loaded_relay() as relay:
            agents, _shells = self._list(relay, [pane])
        self.assertEqual(agents[0]["agent"], "claude")
        self.assertTrue(agents[0]["has_session"])
        self.assertEqual(relay.pane_session_map["w7:p1"]["value"], "abc-123")

    def test_a_pane_with_neither_name_stays_a_shell(self):
        panes = [
            self._pane(pane_id="w7:p1", agent_status="unknown"),
            self._pane(pane_id="w7:p2", agent=None, agent_session=None, agent_status="unknown"),
            self._pane(pane_id="w7:p3", agent="", agent_session={"kind": "id", "value": "x"}),
            self._pane(pane_id="w7:p4", agent_session="hermes"),
        ]
        with loaded_relay(shell_panes="1") as relay:
            agents, shells = self._list(relay, panes)
        self.assertEqual(agents, [])
        self.assertEqual([s["pane_id"] for s in shells], ["w7:p1", "w7:p2", "w7:p3", "w7:p4"])
        self.assertTrue(all(relay.live_upload_refs("local")[pid] is None
                            for pid in ("w7:p1", "w7:p2", "w7:p3", "w7:p4")))


class RelayPaneFieldTests(unittest.TestCase):
    """`pane list` already reports these; dropping them cost the clients real capability."""

    PANE_LIST = {
        "result": {
            "panes": [
                {
                    "pane_id": "w0:p1", "agent": "claude", "agent_status": "idle",
                    "cwd": "/home/dev/project", "workspace_id": "w0", "tab_id": "w0:t1",
                    # A working title, not the harness banner: activity_title drops the banner
                    # (RelayTerminalTitleTests covers that), so a banner here would prove nothing
                    # about whether the field is carried through at all.
                    "terminal_title_stripped": "fix the poll tick",
                    "agent_session": {"agent": "claude", "kind": "id", "value": "abc-123"},
                    "scroll": {"offset_from_bottom": 0, "max_offset_from_bottom": 0,
                               "viewport_rows": 67},
                },
                {
                    # A shell pane: no agent, so it is still filtered out (that is P2's job), and
                    # it is the pane shape that HAS a scrollback ring.
                    "pane_id": "w0:p2", "agent": None, "agent_status": "unknown",
                    "cwd": "/home/dev/project", "workspace_id": "w0", "tab_id": "w0:t1",
                    "scroll": {"offset_from_bottom": 0, "max_offset_from_bottom": 9612,
                               "viewport_rows": 33},
                },
            ]
        }
    }

    def test_agent_entries_carry_scrollback_depth_title_and_session_presence(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=json.dumps(self.PANE_LIST)):
                agents = relay.get_agents_from_host()

            self.assertEqual([a["pane_id"] for a in agents], ["w0:p1"])
            agent = agents[0]
            self.assertEqual(agent["title"], "fix the poll tick")
            # An agent TUI on the alternate screen: nothing behind the viewport, which is how a
            # client knows not to offer "load older".
            self.assertEqual(agent["scrollback"], 0)
            self.assertEqual(agent["viewport_rows"], 67)
            self.assertTrue(agent["has_session"])
            # The ref itself stays server-side -- no client needs a session uuid.
            self.assertNotIn("agent_session", agent)
            self.assertEqual(relay.pane_session_map["w0:p1"]["value"], "abc-123")

    def test_a_session_reported_for_a_different_harness_is_not_trusted(self):
        """herdr keeps reporting the LAST session a pane announced, across harness swaps."""
        panes = json.loads(json.dumps(self.PANE_LIST))
        panes["result"]["panes"][0]["agent"] = "pi"
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=json.dumps(panes)):
                agents = relay.get_agents_from_host()
            self.assertFalse(agents[0]["has_session"])
            self.assertNotIn("w0:p1", relay.pane_session_map)

    def test_stale_panes_drop_their_session_ref(self):
        with loaded_relay() as relay:
            relay.known_panes.add("gone")
            relay.pane_session_map["gone"] = {"kind": "id", "value": "abc-123"}
            relay.update_pane_maps([])
            self.assertNotIn("gone", relay.pane_session_map)

    def test_get_history_reports_why_it_has_nothing_and_spawns_nothing(self):
        """A pane that names no session gets that as the answer -- not a bare empty list, which
        read as 'this pane has no history' on every pane of every relay."""
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps({"type": "get_history", "pane_id": pane_id})])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "run_herdr") as run:
                asyncio.run(relay.handle_client(ws))
            # No herdr subprocess, and for a remote pane no SSH round trip: the answer comes from
            # state the poll loop already has.
            run.assert_not_called()
            self.assertEqual(
                json.loads(ws.sent[0]),
                {"type": "history", "pane_id": pane_id, "messages": [], "total": 0,
                 "has_more": False, "title": "", "agent": "", "file_truncated": False,
                 "unavailable": "no-session"},
            )

    def test_get_history_reads_the_transcript_the_pane_names(self):
        pane_id = "w0:p1"
        session_id = "1b3d9f8a-2c4e-4a6b-8d0f-112233445566"
        rows = [
            {"type": "ai-title", "aiTitle": "porting the reader"},
            {"type": "user", "uuid": "u1", "timestamp": "2026-08-21T00:00:00Z",
             "message": {"role": "user", "content": "does this work?"}},
            {"type": "assistant", "uuid": "a1", "timestamp": "2026-08-21T00:00:01Z",
             "message": {"role": "assistant", "content": [{"type": "text", "text": "it does"}]}},
        ]
        with loaded_relay() as relay, tempfile.TemporaryDirectory() as root:
            project = Path(root) / "-home-someone-project"
            project.mkdir()
            (project / f"{session_id}.jsonl").write_text(
                "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
            )
            relay.transcript.LOCAL_ROOTS = [root]
            relay.transcript.cache_clear()
            relay.known_panes.add(pane_id)
            relay.agent_cache[pane_id] = {"pane_id": pane_id, "agent": "claude"}
            relay.pane_session_map[pane_id] = {"kind": "id", "value": session_id}
            ws = _FakeWebSocket([json.dumps({"type": "get_history", "pane_id": pane_id})])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "run_herdr") as run:
                asyncio.run(relay.handle_client(ws))
            run.assert_not_called()
            payload = json.loads(ws.sent[0])
        self.assertEqual(payload["unavailable"], None)
        self.assertEqual(payload["title"], "porting the reader")
        self.assertEqual(payload["agent"], "claude")
        self.assertEqual([(m["role"], m["text"]) for m in payload["messages"]],
                         [("user", "does this work?"), ("assistant", "it does")])
        self.assertEqual(payload["total"], 2)
        self.assertFalse(payload["has_more"])

    def test_get_history_reads_codex_rollouts_locally_and_over_ssh(self):
        pane_id = "w0:p1"
        session_id = "1b3d9f8a-2c4e-4a6b-8d0f-112233445566"
        rows = [{"type": "response_item", "timestamp": "2026-10-23T12:00:00Z",
                 "payload": {"type": "message", "role": role,
                             "content": [{"type": kind, "text": text}]}}
                for role, kind, text in (("user", "input_text", "does this work?"),
                                         ("assistant", "output_text", "it does"))]
        blob = ("\n".join(json.dumps(row) for row in rows) + "\n").encode()
        frame = f"SIZE {len(blob)}\n".encode() + blob
        for remote in (None, "build-box"):
            with self.subTest(remote=remote), loaded_relay() as relay, \
                 tempfile.TemporaryDirectory() as root:
                directory = Path(root) / "2026" / "10" / "23"
                directory.mkdir(parents=True)
                (directory / f"rollout-2026-10-23T12-00-00-{session_id}.jsonl").write_bytes(blob)
                relay.transcript.cache_clear()
                relay.known_panes.add(pane_id)
                relay.agent_cache[pane_id] = {"pane_id": pane_id, "agent": "codex"}
                relay.pane_session_map[pane_id] = {
                    "agent": "codex", "kind": "id", "value": session_id}
                if remote:
                    relay.pane_remote_map[pane_id] = remote
                ws = _FakeWebSocket([json.dumps({"type": "get_history", "pane_id": pane_id})])
                completed = subprocess.CompletedProcess([], 0, stdout=frame, stderr=b"")
                with mock.patch.object(relay.transcript, "CODEX_ROOTS", [root]), \
                     mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                     mock.patch.object(relay, "run_herdr") as herdr, \
                     mock.patch.object(relay.subprocess, "run", return_value=completed) as ssh:
                    asyncio.run(relay.handle_client(ws))
                herdr.assert_not_called()
                payload = json.loads(ws.sent[0])
                self.assertEqual((payload["type"], payload["agent"], payload["unavailable"]),
                                 ("history", "codex", None))
                self.assertEqual([(m["role"], m["text"]) for m in payload["messages"]],
                                 [("user", "does this work?"), ("assistant", "it does")])
                if remote:
                    ssh.assert_called_once()
                    self.assertIn(f"rollout-*-{session_id}.jsonl", ssh.call_args.args[0][-1])
                    self.assertNotIn(".claude", ssh.call_args.args[0][-1])
                else:
                    ssh.assert_not_called()

    def test_get_history_refuses_a_nonsense_cursor_type(self):
        pane_id = "w0:p1"
        with loaded_relay() as relay:
            relay.known_panes.add(pane_id)
            ws = _FakeWebSocket([json.dumps(
                {"type": "get_history", "pane_id": pane_id, "before": {"not": "a cursor"}}
            )])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()):
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(json.loads(ws.sent[0]),
                             {"type": "error", "message": "invalid history cursor"})

    def test_get_history_on_a_remote_pane_runs_one_locked_ssh_probe(self):
        pane_id = "w0:p1"
        session_id = "1b3d9f8a-2c4e-4a6b-8d0f-112233445566"
        row = json.dumps({"type": "user", "uuid": "u1", "timestamp": "2026-08-21T00:00:00Z",
                          "message": {"role": "user", "content": "from the far side"}})
        body = (f"SIZE {len(row) + 1}\n" + row + "\n").encode()
        with loaded_relay() as relay:
            relay.transcript.cache_clear()
            relay.known_panes.add(pane_id)
            relay.pane_remote_map[pane_id] = "build-box"
            relay.agent_cache[pane_id] = {"pane_id": pane_id, "agent": "claude"}
            relay.pane_session_map[pane_id] = {"kind": "id", "value": session_id}
            completed = subprocess.CompletedProcess([], 0, stdout=body, stderr=b"")
            ws = _FakeWebSocket([json.dumps({"type": "get_history", "pane_id": pane_id})])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay.subprocess, "run", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))
            payload = json.loads(ws.sent[0])
            command = run.call_args[0][0]
        self.assertEqual(payload["unavailable"], None)
        self.assertEqual([m["text"] for m in payload["messages"]], ["from the far side"])
        self.assertFalse(payload["file_truncated"])
        # Same SSH terms as every other remote read, and the whole script is one argv element.
        self.assertEqual(command[:1 + len(relay.SSH_BASE_ARGS) + 1],
                         ["ssh", *relay.SSH_BASE_ARGS, "build-box"])
        self.assertEqual(len(command), 1 + len(relay.SSH_BASE_ARGS) + 2)
        self.assertIn(f"{session_id}.jsonl", command[-1])
        self.assertTrue(command[-1].startswith("sh -c "))


class RelayTerminalTitleTests(unittest.TestCase):
    """The title is live activity or it is the harness saying its own name -- never a session."""

    def test_a_working_agents_activity_survives_and_the_banner_does_not(self):
        with loaded_relay() as relay:
            # What a working claude puts there.
            self.assertEqual(relay.activity_title("fix P0, draft the P1 plan", "claude"),
                             "fix P0, draft the P1 plan")
            # What an idle or done one leaves behind. Measured on this host: of nine agent panes,
            # seven reported no title and the two that did reported exactly this.
            self.assertEqual(relay.activity_title("Claude Code", "claude"), "")
            self.assertEqual(relay.activity_title("\u2733 Claude Code", "claude"), "")
            # Prefix matching, so a new harness needs no entry in a list.
            self.assertEqual(relay.activity_title("Codex", "codex"), "")
            self.assertEqual(relay.activity_title("OpenCode", "opencode"), "")
            self.assertEqual(relay.activity_title(None, "claude"), "")
            # A title that merely mentions the harness is still a title.
            self.assertEqual(relay.activity_title("porting the claude reader", "claude"),
                             "porting the claude reader")


class RelaySpacesTests(unittest.TestCase):
    """`pane list` gives ids; the names, numbering and focus live in workspace/tab list."""

    WORKSPACES = {"result": {"type": "workspace_list", "workspaces": [
        {"workspace_id": "w1", "label": "herdr-remote", "number": 1, "focused": True,
         "tab_count": 1, "pane_count": 3, "active_tab_id": "w1:t1", "agent_status": "idle",
         "worktree": {"repo_name": "herdr-remote", "is_linked_worktree": False}},
        {"workspace_id": "w2", "label": "kv-tool", "number": 2, "focused": False,
         "tab_count": 2, "pane_count": 2, "active_tab_id": "w2:t2", "agent_status": "unknown"},
    ]}}
    TABS = {"result": {"type": "tab_list", "tabs": [
        {"tab_id": "w1:t1", "workspace_id": "w1", "label": "1", "number": 1, "focused": True,
         "pane_count": 3},
        {"tab_id": "w2:t1", "workspace_id": "w2", "label": "1", "number": 1, "focused": False,
         "pane_count": 1},
        {"tab_id": "w2:t2", "workspace_id": "w2", "label": "feat/kv-tool-v2", "number": 2,
         "focused": False, "pane_count": 1},
    ]}}

    @classmethod
    def herdr_stub(cls, *args, remote=None, **kwargs):
        if args[:2] == ("workspace", "list"):
            return json.dumps(cls.WORKSPACES)
        if args[:2] == ("tab", "list"):
            return json.dumps(cls.TABS)
        return ""

    def test_labels_numbering_focus_and_the_full_pane_count_come_through(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                spaces = relay.get_all_spaces()

        workspaces = spaces["workspaces"]
        self.assertEqual([w["workspace_id"] for w in workspaces], ["w1", "w2"])
        # The name the operator gave the space -- not the basename of some pane's cwd, which is
        # all a client can guess from `agents`.
        self.assertEqual(workspaces[0]["label"], "herdr-remote")
        self.assertEqual(workspaces[0]["number"], 1)
        self.assertTrue(workspaces[0]["focused"])
        self.assertEqual(workspaces[0]["repo"], "herdr-remote")
        # Every pane, not just the agent ones the relay lists: the difference is how much of the
        # workspace a client still cannot see.
        self.assertEqual(workspaces[0]["pane_count"], 3)
        self.assertEqual(workspaces[1]["repo"], "")
        self.assertEqual([w["host"] for w in workspaces], ["local", "local"])
        # A renamed tab is the only place that name exists.
        self.assertEqual([t["label"] for t in spaces["tabs"]], ["1", "1", "feat/kv-tool-v2"])
        self.assertTrue(spaces["tabs"][0]["focused"])

    def test_a_failed_hierarchy_read_keeps_the_last_good_one(self):
        """herdr always has a workspace, so an empty list is the CLI failing -- not a client's
        chip strip going blank until the next tick."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                relay.refresh_spaces(force=True)
            self.assertEqual(len(relay.spaces_cache["workspaces"]), 2)
            with mock.patch.object(relay, "run_herdr", return_value=""):
                spaces = relay.refresh_spaces(force=True)
            self.assertEqual(len(spaces["workspaces"]), 2)

    def test_the_hierarchy_is_not_re_read_on_every_pane_poll(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub) as run:
                for _ in range(relay.SPACES_POLL_INTERVAL):
                    relay.refresh_spaces()
                reads = [c.args[:2] for c in run.call_args_list]
            # One pass of two calls for the whole interval, not one pass per tick.
            self.assertEqual(reads, [("workspace", "list"), ("tab", "list")])

    def test_a_mutation_refreshes_the_hierarchy_on_the_next_tick(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                relay.refresh_spaces(force=True)
            relay.mark_spaces_dirty()
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub) as run:
                relay.refresh_spaces()
                self.assertEqual([c.args[:2] for c in run.call_args_list],
                                 [("workspace", "list"), ("tab", "list")])

    def test_the_agents_snapshot_carries_the_hierarchy(self):
        with loaded_relay() as relay:
            ws = _FakeWebSocket([])
            with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                 mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                asyncio.run(relay.send_current_snapshot(ws))
            # Not sent[0]: the snapshot opens with `sessions`, so pick the message by type
            # rather than by position, which would break again the next time one is added.
            sent = [json.loads(m) for m in ws.sent]
            payload = next(m for m in sent if m["type"] == "agents")
        self.assertEqual([w["label"] for w in payload["spaces"]["workspaces"]],
                         ["herdr-remote", "kv-tool"])

    def test_an_id_that_two_hosts_both_use_is_refused_rather_than_guessed(self):
        """Every herdr numbers its own workspaces w1, w2, ... so an id alone is not an address."""
        with loaded_relay() as relay:
            relay.workspace_remote_map[("local", "w1")] = None
            relay.workspace_remote_map[("build-box", "w1")] = "build-box"
            ok, remote, error = relay.resolve_space("workspace", "w1")
            self.assertFalse(ok)
            self.assertIn("build-box", error)
            self.assertIn("host required", error)
            # With the host named it resolves, and to that host's remote.
            self.assertEqual(relay.resolve_space("workspace", "w1", "build-box"),
                             (True, "build-box", ""))
            self.assertEqual(relay.resolve_space("workspace", "w1", "local"), (True, None, ""))
            self.assertFalse(relay.resolve_space("workspace", "w9")[0])

    def _run(self, relay, message):
        ws = _FakeWebSocket([json.dumps(message)])
        completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
        with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
             mock.patch.object(relay, "run_herdr_result", return_value=completed) as run:
            asyncio.run(relay.handle_client(ws))
        calls = [c.args for c in run.call_args_list]
        return [json.loads(m) for m in ws.sent], calls

    def _relay_with_hierarchy(self, relay):
        with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
            relay.refresh_spaces(force=True)

    def test_focus_routes_by_which_id_the_client_sent(self):
        with loaded_relay() as relay:
            self._relay_with_hierarchy(relay)
            relay.known_panes.add("w1:p1")

            sent, calls = self._run(relay, {"type": "focus", "pane_id": "w1:p1"})
            # A pane is focused through `agent focus`, which walks up to its tab and workspace.
            self.assertEqual(calls, [("agent", "focus", "w1:p1")])
            self.assertEqual(sent[-1], {"type": "command_result", "command": "focus", "ok": True})

            _, calls = self._run(relay, {"type": "focus", "tab_id": "w2:t2"})
            self.assertEqual(calls, [("tab", "focus", "w2:t2")])

            _, calls = self._run(relay, {"type": "focus", "workspace_id": "w2"})
            self.assertEqual(calls, [("workspace", "focus", "w2")])

    def test_focus_refuses_ids_it_has_never_seen(self):
        with loaded_relay() as relay:
            self._relay_with_hierarchy(relay)
            for message, expected in (
                ({"type": "focus", "pane_id": "w9:p9"}, "unknown pane_id"),
                ({"type": "focus", "tab_id": "w9:t9"}, "unknown tab_id"),
                ({"type": "focus", "workspace_id": "w9"}, "unknown workspace_id"),
                ({"type": "focus"}, "pane_id, tab_id or workspace_id required"),
            ):
                sent, calls = self._run(relay, message)
                self.assertEqual(sent[-1], {"type": "error", "message": expected})
                self.assertEqual(calls, [])

    def test_create_tab_checks_the_workspace_exists_and_targets_its_host(self):
        with loaded_relay() as relay:
            self._relay_with_hierarchy(relay)
            relay.workspace_remote_map[("build-box", "wZ")] = "build-box"

            sent, calls = self._run(relay, {"type": "create_tab", "workspace_id": "made-up"})
            # Was passed through to the CLI unchecked, which also meant a remote workspace id
            # created its tab on the relay's own machine.
            self.assertEqual(sent[-1], {"type": "error", "message": "unknown workspace_id"})
            self.assertEqual(calls, [])

            ws = _FakeWebSocket([json.dumps({"type": "create_tab", "workspace_id": "wZ"})])
            completed = subprocess.CompletedProcess([], 0, stdout="", stderr="")
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "run_herdr_result", return_value=completed) as run:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(run.call_args.kwargs["remote"], "build-box")
            self.assertEqual(json.loads(ws.sent[-1]), {"type": "tab_created", "ok": True})

    def test_rename_and_close_tab_reach_herdr_at_all(self):
        """Both messages were sent by the web client and handled by nobody."""
        with loaded_relay() as relay:
            self._relay_with_hierarchy(relay)

            sent, calls = self._run(
                relay, {"type": "rename_tab", "tab_id": "w2:t2", "label": "release prep"})
            self.assertEqual(calls, [("tab", "rename", "w2:t2", "release prep")])
            self.assertEqual(sent[-1],
                             {"type": "command_result", "command": "rename_tab", "ok": True})

            sent, calls = self._run(relay, {"type": "close_tab", "tab_id": "w2:t2"})
            self.assertEqual(calls, [("tab", "close", "w2:t2")])
            self.assertEqual(sent[-1],
                             {"type": "command_result", "command": "close_tab", "ok": True})

    def test_a_label_that_would_be_read_as_a_flag_or_a_newline_is_refused(self):
        with loaded_relay() as relay:
            self._relay_with_hierarchy(relay)
            for label in ("", "   ", "--clear", "-x", "x" * (relay.MAX_LABEL_LEN + 1)):
                sent, calls = self._run(
                    relay, {"type": "rename_tab", "tab_id": "w2:t2", "label": label})
                self.assertEqual(sent[-1]["type"], "error")
                self.assertEqual(calls, [])
            # A newline would be written straight into herdr's tab strip.
            _, calls = self._run(
                relay, {"type": "rename_tab", "tab_id": "w2:t2", "label": "one\ntwo"})
            self.assertEqual(calls, [("tab", "rename", "w2:t2", "one two")])

    def test_renaming_an_agent_asks_herdr_instead_of_typing_at_the_agent(self):
        """The web client used to send `/rename x` as pane text: claude has no such command, so it
        landed in the composer as literal characters."""
        with loaded_relay() as relay:
            relay.known_panes.add("w1:p1")
            sent, calls = self._run(
                relay, {"type": "rename_agent", "pane_id": "w1:p1", "label": "reader port"})
            self.assertEqual(calls, [("agent", "rename", "w1:p1", "reader port")])
            self.assertEqual(sent[-1],
                             {"type": "command_result", "command": "rename_agent", "ok": True})

            _, calls = self._run(relay, {"type": "rename_agent", "pane_id": "w1:p1", "clear": True})
            self.assertEqual(calls, [("agent", "rename", "w1:p1", "--clear")])

            sent, calls = self._run(
                relay, {"type": "rename_agent", "pane_id": "nope", "label": "x"})
            self.assertEqual(sent[-1], {"type": "error", "message": "unknown pane_id"})
            self.assertEqual(calls, [])


class RelayShellPaneTests(unittest.TestCase):
    """Panes with no agent in them.

    Two thirds of the panes on a real herdr host are these -- 20 of 30 here -- and the relay used
    to drop every one on the floor. Listing them is free; writing to one is arbitrary command
    execution, which is why HERDR_SHELL_PANES gates the lot.
    """

    PANE_LIST = json.dumps({"result": {"panes": [
        {"pane_id": "w1:p1", "agent": "claude", "agent_status": "idle", "cwd": "/work/api",
         "workspace_id": "w1", "tab_id": "w1:t1", "focused": True,
         "scroll": {"max_offset_from_bottom": 0, "viewport_rows": 40}},
        {"pane_id": "w1:p2", "agent_status": "unknown", "cwd": "/work/api",
         "workspace_id": "w1", "tab_id": "w1:t1", "focused": False,
         "scroll": {"max_offset_from_bottom": 693, "viewport_rows": 35}},
        {"pane_id": "w2:p9", "agent_status": "unknown", "cwd": "/srv/logs",
         "workspace_id": "w2", "tab_id": "w2:t1", "focused": False,
         "scroll": {"max_offset_from_bottom": 0, "viewport_rows": 24}},
    ]}})

    def herdr_stub(self, *args, remote=None):
        if args[:2] == ("pane", "list"):
            return self.PANE_LIST
        return ""

    def test_shell_panes_stay_invisible_until_the_switch_is_on(self):
        """Default off: a relay that gains a remote shell on upgrade would be a nasty surprise."""
        with loaded_relay() as relay:
            self.assertFalse(relay.SHELL_PANES)
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                agents, shells = relay.list_panes_from_host()
            self.assertEqual([a["pane_id"] for a in agents], ["w1:p1"])
            self.assertEqual(shells, [])

    def test_the_switch_lists_them_without_disturbing_the_agents(self):
        with loaded_relay(shell_panes="1") as relay:
            self.assertTrue(relay.SHELL_PANES)
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                agents, shells = relay.list_panes_from_host()
            self.assertEqual([a["pane_id"] for a in agents], ["w1:p1"])
            self.assertEqual([s["pane_id"] for s in shells], ["w1:p2", "w2:p9"])
            first = shells[0]
            self.assertEqual(first["project"], "api")
            self.assertEqual(first["tab_id"], "w1:t1")
            self.assertEqual(first["host"], "local")
            # The one thing an agent pane never has. A client uses it to decide whether "load
            # older" can return anything at all.
            self.assertEqual(first["scrollback"], 693)
            # None of the agent-only keys, because six clients read `agents` and would render a
            # shell pane as a harness-less agent card.
            for absent in ("agent", "status", "has_session", "title"):
                self.assertNotIn(absent, first)

    def test_a_pane_keeps_its_place_in_herdrs_own_list(self):
        """Splitting one `pane list` in two throws away which pane sits where, and nothing else in
        the record brings it back.

        `pane list` answers in the order the operator sees the panes -- verified against
        `pane layout` on every tab of this host, the same split-tree walk, top-left first -- and
        that is not derivable from the ids: `pane swap` and `pane move` rearrange panes, and the id
        suffix is a creation counter in a base wider than ten, so `w6:t1` reads pH, p15, p12 on
        screen and sorts to p12, p15, pH. The shell pane in the middle of it is the case the split
        loses outright, since a client merging the two arrays draws it last.
        """
        listing = json.dumps({"result": {"panes": [
            {"pane_id": "w6:pH", "agent": "claude", "agent_status": "idle", "cwd": "/work/db",
             "workspace_id": "w6", "tab_id": "w6:t1"},
            {"pane_id": "w6:p12", "agent_status": "unknown", "cwd": "/work/db",
             "workspace_id": "w6", "tab_id": "w6:t1"},
            {"pane_id": "w6:p15", "agent": "claude", "agent_status": "idle", "cwd": "/work/db",
             "workspace_id": "w6", "tab_id": "w6:t1"},
        ]}})
        with loaded_relay(shell_panes="1") as relay:
            with mock.patch.object(relay, "run_herdr",
                                   side_effect=lambda *a, remote=None: listing if a[:2] == ("pane", "list") else ""):
                agents, shells = relay.list_panes_from_host()
            self.assertEqual([(p["pane_id"], p["order"]) for p in agents],
                             [("w6:pH", 0), ("w6:p15", 2)])
            self.assertEqual([(p["pane_id"], p["order"]) for p in shells], [("w6:p12", 1)])

    def test_only_one_pane_list_serves_both_kinds(self):
        """The CLI call is the cost -- 12ms locally, an SSH round trip remotely, every poll."""
        with loaded_relay(shell_panes="1") as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub) as run:
                relay.list_panes_from_host()
            calls = [c.args[:2] for c in run.call_args_list]
            # Exactly one, not "the only call": the same pass also reads `workspace list` for the
            # workspace_label an agent entry carries. What must not happen is a second `pane list`
            # because agents and shells were collected separately.
            self.assertEqual(calls.count(("pane", "list")), 1, calls)

    def test_a_shell_pane_becomes_addressable(self):
        with loaded_relay(shell_panes="1") as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                agents, shells = relay.get_all_panes()
            relay.update_pane_maps(agents, shells)
            self.assertIn("w1:p2", relay.known_panes)
            self.assertIn("w1:p2", relay.shell_pane_map)
            # ...but not as an agent: the blocked-prompt machinery reads agent_cache.
            self.assertNotIn("w1:p2", relay.agent_cache)

    def test_a_caller_with_no_shell_list_does_not_evict_them(self):
        """event_push-shaped callers pass agents only; that must not sweep every shell pane."""
        with loaded_relay(shell_panes="1") as relay:
            with mock.patch.object(relay, "run_herdr", side_effect=self.herdr_stub):
                agents, shells = relay.get_all_panes()
            relay.update_pane_maps(agents, shells)
            relay.update_pane_maps(agents)
            self.assertIn("w1:p2", relay.known_panes)
            self.assertIn("w1:p2", relay.shell_pane_map)

    def test_free_text_runs_as_a_command_on_a_shell_pane(self):
        """No question to detect, no approval to match: the text is a command and Enter runs it."""
        with loaded_relay(shell_panes="1") as relay:
            relay.known_panes.add("w1:p2")
            relay.shell_pane_map["w1:p2"] = {"pane_id": "w1:p2", "tab_id": "w1:t1"}
            ws = _FakeWebSocket([json.dumps(
                {"type": "respond", "pane_id": "w1:p2", "text": "ls -la"})])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane") as read_pane, \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(
                [c.args for c in mutate.call_args_list],
                [("pane", "send-text", "w1:p2", "ls -la"),
                 ("pane", "send-keys", "w1:p2", "Enter")],
            )
            # The question path is skipped outright rather than fed shell output and tricked.
            read_pane.assert_not_called()
            self.assertTrue(json.loads(ws.sent[-1])["ok"])

    def test_free_text_is_still_refused_on_an_agent_pane(self):
        """The shell branch must not have opened the agent one."""
        with loaded_relay(shell_panes="1") as relay:
            relay.known_panes.add("w1:p1")
            content = "Approve this tool?"
            ws = _FakeWebSocket([json.dumps(
                {"type": "respond", "pane_id": "w1:p1", "text": "rm -rf /",
                 "prompt_id": relay.question_prompt_id("w1:p1", content)})])
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "read_pane", return_value=content), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                asyncio.run(relay.handle_client(ws))
            mutate.assert_not_called()
            self.assertIn("detected question", json.loads(ws.sent[-1])["message"])

    def test_process_info_is_sent_only_when_asked_for(self):
        """One extra CLI call, so a mirror refresh must not pay it every tick."""
        info = json.dumps({"result": {"process_info": {"foreground_processes": [
            {"name": "vim", "cmdline": "vim relay/herdr_relay.py", "pid": 42}]}}})

        def stub(*args, remote=None):
            return info if args[:2] == ("pane", "process-info") else "output"

        for asked, expected in ((True, "vim"), (False, None)):
            with self.subTest(process=asked), loaded_relay(shell_panes="1") as relay:
                relay.known_panes.add("w1:p2")
                request = {"type": "read_pane", "pane_id": "w1:p2"}
                if asked:
                    request["process"] = True
                ws = _FakeWebSocket([json.dumps(request)])
                with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
                     mock.patch.object(relay, "run_herdr", side_effect=stub) as run:
                    asyncio.run(relay.handle_client(ws))
                reply = json.loads(ws.sent[-1])
                self.assertEqual((reply.get("process") or {}).get("name"), expected)
                asked_for_it = any(c.args[:2] == ("pane", "process-info")
                                   for c in run.call_args_list)
                self.assertEqual(asked_for_it, asked)


class RelayPaneWalkTests(unittest.TestCase):
    """Focusing a pane herdr has no command for."""

    LAYOUT = {
        "w1:p1": {"x": 0, "y": 0, "width": 120, "height": 70},    # left half
        "w1:p2": {"x": 120, "y": 0, "width": 120, "height": 35},  # right top
        "w1:p3": {"x": 120, "y": 35, "width": 120, "height": 35},  # right bottom
    }

    def layout_json(self, focused):
        return json.dumps({"result": {"layout": {
            "focused_pane_id": focused,
            "panes": [{"pane_id": pid, "focused": pid == focused, "rect": rect}
                      for pid, rect in self.LAYOUT.items()],
        }}})

    def test_a_cell_is_taller_than_it_is_wide_so_overlap_picks_the_axis(self):
        """Raw dx vs dy would call p1 -> p3 a vertical move; they share no rows, so it isn't."""
        with loaded_relay() as relay:
            left, right_top, right_bottom = (self.LAYOUT[k] for k in
                                             ("w1:p1", "w1:p2", "w1:p3"))
            self.assertEqual(relay.walk_direction(left, right_top), "right")
            self.assertEqual(relay.walk_direction(right_top, left), "left")
            self.assertEqual(relay.walk_direction(right_top, right_bottom), "down")
            self.assertEqual(relay.walk_direction(right_bottom, right_top), "up")
            # p1 spans every row p3 does, so it is a horizontal neighbour despite the offset.
            self.assertEqual(relay.walk_direction(left, right_bottom), "right")

    def test_the_walk_focuses_the_tab_then_steps_to_the_pane(self):
        with loaded_relay(shell_panes="1") as relay:
            focused = ["w1:p1"]

            def reader(*args, remote=None):
                return self.layout_json(focused[0]) if args[:2] == ("pane", "layout") else ""

            def mutator(*args, remote=None):
                if args[:2] == ("pane", "focus"):
                    focused[0] = {"right": "w1:p2", "down": "w1:p3"}.get(args[3], focused[0])
                return True

            with mock.patch.object(relay, "run_herdr", side_effect=reader), \
                 mock.patch.object(relay, "_mutate_herdr", side_effect=mutator) as mutate:
                self.assertTrue(relay.focus_shell_pane("w1:p3", "w1:t1"))

            calls = [c.args for c in mutate.call_args_list]
            self.assertEqual(calls[0], ("tab", "focus", "w1:t1"))
            self.assertEqual([c[3] for c in calls[1:]], ["right", "down"])

    def test_a_step_that_moves_nothing_stops_the_walk(self):
        """A wall, or a layout walk_direction does not model. Either way: not a loop."""
        with loaded_relay(shell_panes="1") as relay:
            def reader(*args, remote=None):
                return self.layout_json("w1:p1") if args[:2] == ("pane", "layout") else ""

            with mock.patch.object(relay, "run_herdr", side_effect=reader), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertFalse(relay.focus_shell_pane("w1:p3", "w1:t1"))
            # tab focus, one step, then it notices the step changed nothing.
            self.assertEqual(len(mutate.call_args_list), 2)

    def test_an_unreadable_layout_fails_rather_than_guesses(self):
        with loaded_relay(shell_panes="1") as relay:
            with mock.patch.object(relay, "run_herdr", return_value="not json"), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True):
                self.assertFalse(relay.focus_shell_pane("w1:p3", "w1:t1"))


class RelaySshMultiplexingTests(unittest.TestCase):
    def test_remote_invocations_reuse_one_connection(self):
        with loaded_relay() as relay:
            if sys.platform == "win32":
                self.skipTest("OpenSSH on Windows has no connection multiplexing")
            args = relay.SSH_BASE_ARGS
            self.assertIn("ControlMaster=auto", args)
            self.assertIn("ControlPersist=60s", args)
            control_path = next(a for a in args if a.startswith("ControlPath="))
            # %C hashes user/host/port to a fixed width so the socket path stays inside the
            # ~104-byte AF_UNIX limit.
            self.assertTrue(control_path.endswith("%C"), control_path)
            self.assertLess(len(control_path), 104)
            # Options first, then the target, then the remote binary -- callers index on that.
            self.assertEqual(args[:4], ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes"])

    def test_every_remote_argument_is_shell_quoted(self):
        """ssh(1): "the arguments will be appended to the command, separated by spaces, before it is
        sent to the server to be executed" -- so the remote SHELL receives one string and an
        unquoted argument becomes remote shell words. Client text reaches this argv through
        agent_prompt, respond, send_text, every rename and create_tab --label. transcript_ssh
        already quotes; this is the same treatment for the CLI path.
        """
        with mock.patch.dict(os.environ, {"HERDR_REMOTES": "build-box"}), loaded_relay() as relay:
            relay.ACTIVE_SESSIONS["build-box"] = "personal"
            payload = "note; touch /tmp/should-not-run #"
            with mock.patch.object(relay.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run:
                relay._invoke_herdr("agent", "prompt", "w1:p1", payload, remote="build-box")
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], "ssh")
            self.assertEqual(argv[-1], relay.shlex.quote(payload))
            # What the remote shell is handed, once ssh has joined the argv with spaces.
            remote_line = " ".join(argv[argv.index("build-box") + 1:])
            self.assertTrue(remote_line.endswith(
                f"agent prompt w1:p1 {relay.shlex.quote(payload)}"), remote_line)
            self.assertNotIn("; touch /tmp/should-not-run #", relay.shlex.split(remote_line))
            # One word, not three: the payload survives as a single argument to herdr.
            self.assertEqual(relay.shlex.split(remote_line)[-1], payload)

    def test_quoting_leaves_an_ordinary_argument_alone(self):
        """shlex.quote only quotes what needs quoting, so every ordinary argument (pane, send-keys,
        w1:p1, Enter, --lines, 100) comes out byte-identical.
        """
        with mock.patch.dict(os.environ, {"HERDR_REMOTES": "build-box"}), loaded_relay() as relay:
            with mock.patch.object(relay.subprocess, "run",
                                   return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")) as run:
                relay._invoke_herdr("pane", "send-keys", "w1:p1", "Enter", remote="build-box")
            argv = run.call_args.args[0]
            # The argv tail after the remote hostname is exactly what _invoke_herdr was called with.
            remote_idx = argv.index("build-box")
            # REMOTE_HERDR + args
            tail = argv[remote_idx + 1:]
            # Ordinary arguments quote to themselves.
            self.assertEqual(tail, [relay.REMOTE_HERDR, "pane", "send-keys", "w1:p1", "Enter"])



CLAUDE_MENU = """\
● Creating empty test file
  ⎿  $ touch /tmp/herdr-perm-test.txt
────────────────────────────────────────────────────────────────────
 Bash command
   touch /tmp/herdr-perm-test.txt
   Create empty test file
 Do you want to proceed?
 ❯ 1. Yes
   2. Yes, and always allow access to /tmp from this project
   3. Yes, and switch to auto mode · auto mode handles these prompts
      for you
   4. No
 Esc to cancel · Tab to amend
"""


# A question menu, as Claude draws one: each answer's description on its own indented line,
# and a rule between the answers it was given and the two it always appends.
CLAUDE_QUESTION_MENU = """\
 Which way?

 ❯ 1. First
     the first one
   2. Second
     the second one
   3. Type something.
────────────────────────────────────────
   4. Chat about this

Enter to select · ↑/↓ to navigate · Esc to cancel
"""

# The same screen with "Type something." chosen. Nothing moves except the cursor and the footer:
# the menu is still there, still parses, and the chosen row is now an inline input.
CLAUDE_QUESTION_FIELD = CLAUDE_QUESTION_MENU.replace(
    "Enter to select · ↑/↓ to navigate · Esc to cancel",
    "Enter to select · ↑/↓ to navigate · ctrl+g to edit in Nvim · Esc to cancel",
)


class ClaudeNumberedMenuTests(unittest.TestCase):
    """Claude Code approval/question menus carry no Codex wording; they are 1..N key menus."""

    def test_a_rule_between_options_does_not_end_the_menu(self):
        # Claude puts one between the answers it was given and the two it always appends, at
        # column 0 -- neither the next number nor a deeper-indented continuation, so it ended the
        # run and took every option below it with it. On a question menu that is the last option,
        # which no client could then reach.
        with loaded_relay() as relay:
            options = relay.detect_numbered_options(CLAUDE_QUESTION_MENU)
            self.assertEqual(len(options), 4)
            self.assertEqual(options[-1], "Chat about this")
            self.assertEqual(relay.numbered_option_key("Chat about this", options), "4")

    def test_the_inline_text_field_is_detected_from_the_footer(self):
        # "Type something." is not a second screen: the menu stays on display and that row
        # becomes an input, so the option list parses identically either way. The footer is the
        # only thing that differs.
        with loaded_relay() as relay:
            self.assertFalse(relay.custom_editor_active(CLAUDE_QUESTION_MENU))
            self.assertTrue(relay.custom_editor_active(CLAUDE_QUESTION_FIELD))
            self.assertEqual(
                relay.detect_numbered_options(CLAUDE_QUESTION_FIELD),
                relay.detect_numbered_options(CLAUDE_QUESTION_MENU),
            )

    def test_text_typed_into_a_focused_field_still_matches_an_option(self):
        # Which is exactly why the key press has to be gated on the field NOT having focus: a
        # digit matches its own option, and a sentence matches an option whose label it equals.
        # Sent as keys, both land in the field as characters and the menu never closes -- "3"
        # then "33" on the second attempt.
        with loaded_relay() as relay:
            options = relay.detect_numbered_options(CLAUDE_QUESTION_FIELD)
            self.assertEqual(relay.numbered_option_key("3", options), "3")
            self.assertEqual(relay.numbered_option_key("Second the second one", options), "2")
            self.assertTrue(relay.custom_editor_active(CLAUDE_QUESTION_FIELD))

    def test_blocked_message_reports_a_focused_text_field(self):
        # Nothing else in the message distinguishes the two states: the menu is still drawn and
        # still parses, so a client has no way to know its option buttons have stopped working.
        with loaded_relay() as relay:
            menu = relay.blocked_message("w1:p1", "claude", "x", "local", CLAUDE_QUESTION_MENU)
            field = relay.blocked_message("w1:p1", "claude", "x", "local", CLAUDE_QUESTION_FIELD)
            self.assertFalse(menu["text_field"])
            self.assertTrue(field["text_field"])
            # ...and the options are identical either way, which is the point.
            self.assertEqual(menu["options"], field["options"])

    def test_a_rule_does_not_glue_unrelated_numbering_together(self):
        # The skip only steps over the divider; a run still ends at the first line that is
        # genuinely neither the next number nor a continuation.
        with loaded_relay() as relay:
            screen = "1. a\n2. b\n\u2500\u2500\u2500\u2500\u2500\u2500\nnot a menu line\n4. d\n"
            self.assertEqual(relay.detect_numbered_options(screen), ["a", "b"])

    def test_detects_menu_and_joins_wrapped_option(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(CLAUDE_MENU), [
                "Yes",
                "Yes, and always allow access to /tmp from this project",
                "Yes, and switch to auto mode · auto mode handles these prompts for you",
                "No",
            ])

    def test_footer_is_not_glued_onto_last_option(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(CLAUDE_MENU)[-1], "No")

    def test_single_item_broken_sequence_and_plain_text_are_not_menus(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options("1. only one\n Esc to cancel"), [])
            self.assertEqual(relay.detect_numbered_options("1. a\n3. c"), [])
            self.assertEqual(relay.detect_numbered_options("plain output\nno menu here"), [])

    def test_earlier_numbered_list_in_output_does_not_shadow_the_menu(self):
        screen = "Steps:\n1. clone\n2. build\n3. run\n\n" + CLAUDE_MENU
        with loaded_relay() as relay:
            options = relay.detect_numbered_options(screen)
            self.assertEqual(len(options), 4)
            self.assertEqual(options[0], "Yes")

    def test_option_key_accepts_number_or_label(self):
        with loaded_relay() as relay:
            options = relay.detect_numbered_options(CLAUDE_MENU)
            self.assertEqual(relay.numbered_option_key("1", options), "1")
            self.assertEqual(relay.numbered_option_key("4", options), "4")
            self.assertEqual(relay.numbered_option_key("yes", options), "1")
            self.assertEqual(relay.numbered_option_key("No", options), "4")
            self.assertIsNone(relay.numbered_option_key("5", options))
            self.assertIsNone(relay.numbered_option_key("0", options))
            self.assertIsNone(relay.numbered_option_key("maybe", options))
            self.assertIsNone(relay.numbered_option_key("1", []))

    def test_blocked_message_marks_claude_menu_as_numbered(self):
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "claude", "project", "local", CLAUDE_MENU)
            self.assertEqual(message["interaction"], "numbered")
            self.assertEqual(len(message["options"]), 4)
            self.assertEqual(message["options"][3], "No")
            self.assertEqual(message["multi_options"], [])

    def test_codex_wording_still_wins_over_numbered_fallback(self):
        screen = "1. yes, single permission\n2. trust, always allow\n3. no (tab to edit)"
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "codex", "project", "local", screen)
            self.assertEqual(message["interaction"], "prompt")
            self.assertEqual(message["options"], relay.TOOL_OPTIONS)

    def test_omp_never_falls_back_to_numbered(self):
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "omp", "project", "local", CLAUDE_MENU)
            self.assertNotEqual(message["interaction"], "numbered")



class GeminiNumberedMenuTests(unittest.TestCase):
    """gemini-cli marks the selected option with `●` and often draws the menu inside a box, so
    each row starts with the border `│`. The rows come from gemini-cli's own render snapshots."""

    def test_reads_the_row_that_carries_the_dot_cursor(self):
        screen = (
            'Allow execution of MCP tool "test-tool" from server "test-server"?\n'
            "\n"
            "● 1. Allow once\n"
            "  2. Allow tool for this session\n"
            "  3. No, suggest changes (esc)\n"
        )
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(screen), [
                "Allow once", "Allow tool for this session", "No, suggest changes (esc)",
            ])

    def test_reads_a_menu_drawn_inside_a_box(self):
        screen = (
            "╭──────────────────────────────────╮\n"
            "│ Apply this change?               │\n"
            "│                                  │\n"
            "│ ● 1. Allow once                  │\n"
            "│   2. Allow for this session      │\n"
            "│   3. No, suggest changes (esc)   │\n"
            "│                                  │\n"
            "╰──────────────────────────────────╯\n"
        )
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(screen), [
                "Allow once", "Allow for this session", "No, suggest changes (esc)",
            ])

    def test_joins_an_option_that_wraps_inside_the_box(self):
        screen = (
            "│ ● 1. Allow once                  │\n"
            "│   2. Allow this command for all  │\n"
            "│      future sessions             │\n"
            "│   3. No, suggest changes (esc)   │\n"
        )
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(screen)[1],
                             "Allow this command for all future sessions")

    def test_a_single_boxed_number_is_not_a_menu(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options("│ 1. only one │\n│ text │"), [])


class AnswerKeyAfterMenuGoneTests(unittest.TestCase):
    """A digit that echoes a prompt_id is an answer to that menu -- never plain typing."""

    ANSWERED_SCREEN = "● Done.\n✻ Crunched for 4s\n❯ "

    def _send_keys(self, relay, keys, prompt_id=None, screen=CLAUDE_MENU):
        pane_id = "pane-1"
        relay.known_panes.add(pane_id)
        message = {"type": "send_keys", "pane_id": pane_id, "keys": keys}
        if prompt_id is not None:
            message["prompt_id"] = prompt_id
        ws = _FakeWebSocket([json.dumps(message)])
        with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()), \
             mock.patch.object(relay, "read_pane", return_value=screen), \
             mock.patch.object(relay, "run_herdr_result") as run:
            run.return_value.returncode = 0
            asyncio.run(relay.handle_client(ws))
        return run, json.loads(ws.sent[-1])

    def test_answer_key_is_refused_once_the_menu_is_gone(self):
        with loaded_relay() as relay:
            stale = relay.question_prompt_id("pane-1", CLAUDE_MENU)
            run, reply = self._send_keys(relay, ["1"], prompt_id=stale, screen=self.ANSWERED_SCREEN)
            run.assert_not_called()
            self.assertIn("prompt changed", reply["message"])

    def test_answer_key_is_delivered_while_the_menu_matches(self):
        with loaded_relay() as relay:
            current = relay.question_prompt_id("pane-1", CLAUDE_MENU)
            run, reply = self._send_keys(relay, ["4"], prompt_id=current)
            self.assertEqual(run.call_args[0][:4], ("pane", "send-keys", "pane-1", "4"))
            self.assertTrue(reply.get("ok"))

    def test_menu_on_screen_still_demands_a_prompt_echo(self):
        with loaded_relay() as relay:
            run, reply = self._send_keys(relay, ["1"])
            run.assert_not_called()
            self.assertIn("prompt changed", reply["message"])

    def test_plain_digit_without_prompt_echo_types_into_an_idle_agent(self):
        with loaded_relay() as relay:
            run, reply = self._send_keys(relay, ["1"], screen=self.ANSWERED_SCREEN)
            self.assertEqual(run.call_args[0][:4], ("pane", "send-keys", "pane-1", "1"))
            self.assertTrue(reply.get("ok"))


class NumberedMenuPromptIdStabilityTests(unittest.TestCase):
    """The prompt_id of a Claude menu must survive the live status region churning around it."""

    MENU = "\n".join([
        " Bash command",
        "   touch /tmp/herdr-diff.txt",
        "   Create empty file in /tmp",
        " Do you want to proceed?",
        " \u276f 1. Yes",
        "   2. Yes, and always allow access to /tmp from this project",
        "   3. Yes, and switch to auto mode",
        "   4. No",
        " Esc to cancel \u00b7 Tab to amend",
    ])

    def _with_status(self, tail):
        # the volatile region herdr also captures a few lines above/below the menu
        return "\u2733 Working\u2026 (%s)\n" % tail + self.MENU

    def test_id_is_identical_as_the_timer_ticks(self):
        with loaded_relay() as relay:
            a = relay.question_prompt_id("pane-1", self._with_status("3s \u00b7 \u2191 21 tokens"))
            b = relay.question_prompt_id("pane-1", self._with_status("6s \u00b7 \u2191 48 tokens"))
            c = relay.question_prompt_id("pane-1", self._with_status("11s \u00b7 \u2191 90 tokens"))
            self.assertEqual(a, b)
            self.assertEqual(b, c)

    def test_id_differs_for_a_menu_with_different_options(self):
        other = self.MENU.replace(
            "2. Yes, and always allow access to /tmp from this project",
            "2. Yes, and always allow access to /etc from this project",
        )
        with loaded_relay() as relay:
            self.assertNotEqual(
                relay.question_prompt_id("pane-1", self.MENU),
                relay.question_prompt_id("pane-1", other),
            )

    def test_id_is_pane_scoped(self):
        with loaded_relay() as relay:
            self.assertNotEqual(
                relay.question_prompt_id("pane-1", self.MENU),
                relay.question_prompt_id("pane-2", self.MENU),
            )

    def test_non_menu_screen_still_hashes_full_content(self):
        with loaded_relay() as relay:
            a = relay.question_prompt_id("pane-1", "just some output\nworking 3s")
            b = relay.question_prompt_id("pane-1", "just some output\nworking 6s")
            self.assertNotEqual(a, b)  # no menu -> old full-content behaviour, still churns


class ClaudeMultiSelectMenuTests(unittest.TestCase):
    """Claude's AskUserQuestion(multiSelect) menu, captured verbatim off a live pane.

    Probed on claude 2.1.269 / herdr 0.9.0. Every screen below is what read_pane() actually
    returned; the key grammar under them was driven by hand against the same pane, and the agent
    recorded the answer ("User answered Claude's questions: Which capabilities? -> Nerd Font,
    Sound") for exactly the rows these tests toggle.
    """

    # The description line under each option is indented to the SAME column as the numbers --
    # that is the whole reason detect_numbered_options() cannot see this menu.
    MENU = """←  ☐ Caps  ✔ Submit  →
Which capabilities?
❯ 1. [ ] Color output
  Use ANSI colors in rendered output.
  2. [ ] Nerd Font
  Assume a Nerd Font is installed and use its
  glyphs/icons.
  3. [ ] Mobile layout
  Render a narrow, mobile-friendly layout.
  4. [ ] Sound
  Enable audio feedback / notification sounds.
  5. [ ] Type something
     Submit
  6. Chat about this
Enter to select · ↑/↓ to navigate · Esc to
cancel"""

    MENU_TWO_TICKED = MENU.replace("2. [ ] Nerd Font", "2. [✔] Nerd Font").replace(
        "4. [ ] Sound", "4. [✔] Sound"
    ).replace("☐ Caps", "☒ Caps")

    REVIEW = """←  ☒ Caps  ✔ Submit  →
Review your answers
 ● Which capabilities?
   → Nerd Font, Sound
Ready to submit your answers?
❯ 1. Submit answers
  2. Cancel"""

    # Same menu with the descriptions gone. detect_numbered_options() CAN read this one, and it
    # glues the "Submit" line onto row 5 -- "[ ] Type something Submit". A submit that looked for
    # the word "submit" among numbered labels would press 5 here and tick a box.
    MENU_NO_DESCRIPTIONS = """←  ☐ Caps  ✔ Submit  →
Which capabilities?
❯ 1. [ ] Color output
  2. [ ] Nerd Font
  3. [ ] Mobile layout
  4. [ ] Sound
  5. [ ] Type something
     Submit
  6. Chat about this"""

    # Single-select: no checkbox on any row, and the descriptions are indented PAST the numbers
    # because no "[ ] " shifts the label right. The plain numbered path owns this one.
    SINGLE_SELECT = """ ☐ Theme
Which theme?
❯ 1. Dark
     Always use the dark color scheme.
  2. Light
     Always use the light color scheme.
  3. Auto
     Follow the system/terminal theme setting.
  4. Type something.
  5. Chat about this
Enter to select · ↑/↓ to navigate · Esc to
cancel"""

    def test_the_menu_detect_numbered_options_cannot_see_is_the_one_this_detector_reads(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_numbered_options(self.MENU), [])
            self.assertEqual(
                [(row["number"], row["label"], row["checked"])
                 for row in relay.detect_checkbox_options(self.MENU)],
                [
                    (1, "Color output", False),
                    (2, "Nerd Font", False),
                    (3, "Mobile layout", False),
                    (4, "Sound", False),
                    (5, "Type something", False),
                ],
            )

    def test_a_multi_select_menu_reaches_clients_as_a_multi_question(self):
        with loaded_relay() as relay:
            message = relay.blocked_message("pane-1", "claude", "project", "local", self.MENU)

            self.assertEqual(message["interaction"], "multi_question")
            self.assertTrue(message["multi"])
            self.assertEqual(
                message["multi_options"],
                ["Color output", "Nerd Font", "Mobile layout", "Sound", "Type something"],
            )
            self.assertEqual(message["selected_options"], [])
            # Options are empty for the same reason omp's multi question empties them: a tap on
            # one of these does NOT answer the question.
            self.assertEqual(message["options"], [])

    def test_ticked_rows_come_back_as_the_selection(self):
        with loaded_relay() as relay:
            message = relay.blocked_message(
                "pane-1", "claude", "project", "local", self.MENU_TWO_TICKED
            )

            self.assertEqual(message["selected_options"], ["Nerd Font", "Sound"])

    def test_a_toggle_does_not_move_the_prompt_id(self):
        """Otherwise the feature works exactly once: the second tap is refused as stale."""
        with loaded_relay() as relay:
            self.assertEqual(
                relay.question_prompt_id("pane-1", self.MENU),
                relay.question_prompt_id("pane-1", self.MENU_TWO_TICKED),
            )

    def test_a_different_question_still_gets_a_different_prompt_id(self):
        with loaded_relay() as relay:
            other = self.MENU.replace("Sound", "Telemetry")
            self.assertNotEqual(
                relay.question_prompt_id("pane-1", self.MENU),
                relay.question_prompt_id("pane-1", other),
            )

    def test_toggling_presses_the_rows_own_digit(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.toggle_question_option("pane-1", "Nerd Font"))

            mutate.assert_called_once_with("pane", "send-keys", "pane-1", "2", remote=None)

    def test_the_digit_is_the_rows_number_not_its_position_in_the_clients_list(self):
        """"Chat about this" carries a number and no checkbox, so the two lists diverge."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                relay.toggle_question_option("pane-1", "Sound")

            mutate.assert_called_once_with("pane", "send-keys", "pane-1", "4", remote=None)

    def test_an_option_that_is_not_on_screen_is_refused(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                self.assertFalse(relay.toggle_question_option("pane-1", "Telemetry"))

            mutate.assert_not_called()

    def test_a_ctrl_g_footer_alone_does_not_refuse_a_toggle(self):
        """This test used to assert the opposite, and the opposite was the bug.

        The footer gains "ctrl+g to edit in <editor>" as soon as the free-text row is TICKED and
        keeps it while the cursor is elsewhere, so treating it as "the input has focus" refused
        every toggle for the rest of the question and emptied the dock. Focus is the cursor's
        position; see test_a_toggle_is_refused_only_while_the_input_has_focus for the real one.
        """
        ticked = self.MENU + "\nctrl+g to edit in vim"
        with loaded_relay() as relay:
            self.assertTrue(relay.custom_editor_active(ticked))
            self.assertFalse(relay.checkbox_field_focused(ticked))
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=ticked), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.toggle_question_option("pane-1", "Nerd Font"))

            mutate.assert_called_once_with("pane", "send-keys", "pane-1", "2", remote=None)

    def test_submit_walks_right_to_the_review_and_reads_its_number(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(
                     relay, "read_pane", side_effect=[self.MENU_TWO_TICKED, self.REVIEW]
                 ), mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.submit_multi_question("pane-1"))

            self.assertEqual(
                mutate.call_args_list,
                [
                    mock.call("pane", "send-keys", "pane-1", "Right", remote=None),
                    mock.call("pane", "send-keys", "pane-1", "1", remote=None),
                ],
            )

    def test_submit_never_presses_the_type_something_row(self):
        """The word "Submit" appears inside the menu itself once descriptions are absent."""
        with loaded_relay() as relay:
            screens = [self.MENU_NO_DESCRIPTIONS] * relay.QUESTION_TAB_LIMIT
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", side_effect=screens), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertFalse(relay.submit_multi_question("pane-1"))

            pressed = {call.args[3] for call in mutate.call_args_list}
            self.assertEqual(pressed, {"Right"})

    # Captured off a live 46-column pane with the "Type something" row selected. The footer that
    # says the field has focus is BROKEN ACROSS TWO LINES at this width, which is the whole point.
    TYPING = """←  ☒ Feat  ✔ Submit  →
Which features?
  1. [ ] Push
  Push notifications
  2. [ ] Widgets
  Home screen widgets
  3. [ ] Telegram
  Telegram integration
  4. [ ] Watch
  Watch app support
❯ 5. [✔]
     Submit
────────────────────────────────
  6. Chat about this
Enter to select · ↑/↓ to navigate · ctrl+g to
edit in Nvim · Esc to cancel"""

    def test_a_wrapped_footer_still_says_the_text_field_has_focus(self):
        """The literal breaks mid-phrase at 46 columns; an unnormalised `in` misses it."""
        with loaded_relay() as relay:
            self.assertTrue(relay.custom_editor_active(self.TYPING))
            message = relay.blocked_message("pane-1", "claude", "project", "local", self.TYPING)
            self.assertTrue(message["text_field"])

    def test_a_toggle_is_refused_on_that_wrapped_screen_too(self):
        """The guard is only worth having if it survives the width the panes actually are."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.TYPING), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                self.assertFalse(relay.toggle_question_option("pane-1", "Push"))

            mutate.assert_not_called()

    def test_an_empty_label_row_is_not_an_option(self):
        """Row 5 loses its text once it becomes the input; it must not become a blank chip."""
        with loaded_relay() as relay:
            self.assertEqual(
                [row["label"] for row in relay.detect_checkbox_options(self.TYPING)],
                ["Push", "Widgets", "Telegram", "Watch"],
            )

    # An agent that printed its OWN numbered checklist, above a live question. Seven rows, so a
    # reader taking max() over the screen lands on row 7 -- a line of the checklist -- instead of
    # the menu's own free-text row.
    CHECKLIST_ABOVE = """Here is the plan I drew up earlier:

  1. [x] read the config
  2. [x] parse the flags
  3. [ ] wire the reader
  4. [ ] add the tests
  5. [ ] update the docs
  6. [ ] ship it
  7. [ ] write the changelog

Now, a question:

←  ☐ Caps  ✔ Submit  →
Which capabilities?
  1. [ ] Color output
  Use ANSI colors in rendered output.
  2. [ ] Nerd Font
  Assume a Nerd Font is installed.
❯ 3. [✔] and dark mode please
     Submit
  4. Chat about this
Enter to select · ↑/↓ to navigate · Esc to cancel"""

    def test_output_above_the_menu_cannot_move_the_free_text_row(self):
        """Every reader takes the last RUN, so a printed checklist above cannot capture them.

        These four disagreeing is not hypothetical: three of them took max() over the whole
        screen, so this screen put the free-text row at 7 while the options read 1..3. The card
        then stayed on its options branch (digits typed into the answer), Submit pressed Right
        from inside the input, and the text was walked six rows down a four-row menu.
        """
        with loaded_relay() as relay:
            self.assertEqual(
                [row["number"] for row in relay.detect_checkbox_options(self.CHECKLIST_ABOVE)],
                [1, 2, 3],
            )
            self.assertEqual(relay.free_text_row_number(self.CHECKLIST_ABOVE), 3)
            self.assertEqual(relay.free_text_value(self.CHECKLIST_ABOVE), "and dark mode please")
            self.assertTrue(relay.checkbox_field_focused(self.CHECKLIST_ABOVE))

    def test_that_screen_types_into_the_menu_and_not_into_the_checklist(self):
        """The end of the same story: the row it walks to, and how far it walks."""
        with loaded_relay() as relay:
            message = relay.blocked_message(
                "pane-1", "claude", "project", "local", self.CHECKLIST_ABOVE
            )
            self.assertTrue(message["text_field"])
            self.assertEqual(message["text_value"], "and dark mode please")
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKLIST_ABOVE), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.deliver_checkbox_free_text("pane-1", "dark mode", None))

            # Cursor already on the row: no tick, no walk, just the backspaces and the text.
            self.assertEqual(
                [call.args[1] for call in mutate.call_args_list], ["send-keys", "send-text"]
            )
            self.assertEqual(
                mutate.call_args_list[0].args[3:],
                tuple(["Backspace"] * len("and dark mode please")),
            )

    # Captured verbatim off the live pane, with the free-text row TICKED and the cursor parked on
    # "Chat about this". The footer advertises ctrl+g here even though nothing has focus -- which
    # is exactly what made custom_editor_active() the wrong test for this menu.
    TICKED_ELSEWHERE = """Which features?
  1. [✔] Push
  Push notifications
  2. [✔] Widgets
  Home screen widgets
  3. [ ] Telegram
  Telegram integration
  4. [ ] Watch
  Watch app support
  5. [✔] Type something
     Submit
──────────────────────────────
❯ 6. Chat about this
Enter to select · ↑/↓ to navigate · ctrl+g to
edit in Nvim · Esc to cancel"""

    # Same screen, cursor moved onto the free-text row. Note it KEEPS its label here, which is why
    # focus is read off the cursor rather than off an empty label.
    FIELD_FOCUSED = TICKED_ELSEWHERE.replace(
        "  5. [✔] Type something", "❯ 5. [✔] Type something"
    ).replace("❯ 6. Chat about this", "  6. Chat about this")

    # What a --source visible read returns once claude's own viewport has scrolled off the menu.
    SCROLLED_AWAY = """❯ Use AskUserQuestion with multiSelect true.
  header 'Feat', question 'Which features?'.
─────────────── 1 new message (ctrl+End) ↓ ────────
←  ☐ Feat  ✔ Submit  →
Which features?"""

    def test_a_ticked_free_text_row_does_not_hide_the_checkboxes(self):
        """The reported bug: tapping "Type something" emptied the dock with no way back."""
        with loaded_relay() as relay:
            # The old test, kept as the reason this needed its own signal at all.
            self.assertTrue(relay.custom_editor_active(self.TICKED_ELSEWHERE))
            self.assertFalse(relay.checkbox_field_focused(self.TICKED_ELSEWHERE))

            message = relay.blocked_message(
                "pane-1", "claude", "project", "local", self.TICKED_ELSEWHERE
            )
            self.assertFalse(message["text_field"])
            self.assertEqual(len(message["multi_options"]), 5)
            self.assertEqual(
                message["selected_options"], ["Push", "Widgets", "Type something"]
            )

    def test_the_cursor_on_the_free_text_row_is_typing_mode(self):
        with loaded_relay() as relay:
            self.assertTrue(relay.checkbox_field_focused(self.FIELD_FOCUSED))
            message = relay.blocked_message(
                "pane-1", "claude", "project", "local", self.FIELD_FOCUSED
            )
            self.assertTrue(message["text_field"])

    def test_a_toggle_is_refused_only_while_the_input_has_focus(self):
        """Refusing on the ticked-but-unfocused screen would kill the menu for good."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.FIELD_FOCUSED), \
                 mock.patch.object(relay, "_mutate_herdr") as mutate:
                self.assertFalse(relay.toggle_question_option("pane-1", "Push"))
            mutate.assert_not_called()

            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.TICKED_ELSEWHERE), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.toggle_question_option("pane-1", "Push"))
            mutate.assert_called_once_with("pane", "send-keys", "pane-1", "1", remote=None)

    def test_the_free_text_row_is_not_in_the_prompt_id(self):
        """Choosing it deletes its own label; an id over the labels would move as you type."""
        without_label = self.TICKED_ELSEWHERE.replace("5. [✔] Type something", "5. [✔]")
        with loaded_relay() as relay:
            self.assertEqual(
                relay.question_prompt_id("pane-1", self.TICKED_ELSEWHERE),
                relay.question_prompt_id("pane-1", without_label),
            )

    def test_a_scrolled_away_menu_is_revealed_rather_than_called_a_changed_question(self):
        """A --source visible read past a scrolled viewport has no menu on it at all."""
        with loaded_relay() as relay:
            self.assertTrue(relay.pane_scrolled_away(self.SCROLLED_AWAY))
            self.assertEqual(relay.detect_checkbox_options(self.SCROLLED_AWAY), [])

            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(
                     relay, "read_pane",
                     side_effect=[self.SCROLLED_AWAY, self.MENU, self.MENU],
                 ), mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.toggle_question_option("pane-1", "Nerd Font"))

            keys = [call.args[3] for call in mutate.call_args_list]
            # ctrl+End goes out as CSI bytes through send-text, then the row's own digit.
            self.assertEqual(keys[-1], "2")
            self.assertIn("send-text", [call.args[1] for call in mutate.call_args_list])

    def test_a_wrapped_scroll_indicator_is_still_recognised(self):
        with loaded_relay() as relay:
            self.assertTrue(relay.pane_scrolled_away("Jump to bottom\n(ctrl+End) \u2193"))
            self.assertFalse(relay.pane_scrolled_away(self.MENU))

    def test_the_cursor_row_and_the_free_text_row_are_found(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.menu_cursor_row(self.MENU), 1)
            self.assertEqual(relay.menu_cursor_row(self.FIELD_FOCUSED), 5)
            self.assertEqual(relay.menu_cursor_row(self.TICKED_ELSEWHERE), 6)
            # The last CHECKBOX row, not the last numbered one: "Chat about this" has no box.
            self.assertEqual(relay.free_text_row_number(self.MENU), 5)

    def test_tapping_the_free_text_row_walks_the_cursor_onto_it(self):
        """Its digit only ticks the box; the input opens when the CURSOR arrives.

        Measured before this: tapping "Type something" left the cursor on row 1, no field open,
        custom_editor_active False -- a lit button, no text box, and a Send the relay then
        refused with "free-text response requires a detected question".
        """
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.toggle_question_option("pane-1", "Type something"))

            # The digit ticks the box (which is what makes the typed answer count), then the
            # cursor walks onto the row, which is what opens the input. Tick first: a digit
            # pressed while the input has focus would be typed into it.
            self.assertEqual(
                mutate.call_args_list,
                [
                    mock.call("pane", "send-keys", "pane-1", "5", remote=None),
                    mock.call("pane", "send-keys", "pane-1",
                              "Down", "Down", "Down", "Down", remote=None),
                ],
            )

    def test_an_ordinary_option_still_takes_its_digit(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                relay.toggle_question_option("pane-1", "Mobile layout")
            mutate.assert_called_once_with("pane", "send-keys", "pane-1", "3", remote=None)

    def test_free_text_focuses_the_input_before_typing(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.MENU), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(
                    relay.deliver_checkbox_free_text("pane-1", "mobile layout only")
                )
            # No trailing Enter: Enter on this row toggles its checkbox, which would leave the
            # answer typed and the option unselected.
            self.assertEqual(
                mutate.call_args_list,
                [
                    mock.call("pane", "send-keys", "pane-1", "5", remote=None),
                    mock.call("pane", "send-keys", "pane-1",
                              "Down", "Down", "Down", "Down", remote=None),
                    mock.call("pane", "send-text", "pane-1", "mobile layout only", remote=None),
                ],
            )

    def test_free_text_on_an_already_focused_input_does_not_move_the_cursor(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.FIELD_FOCUSED), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.deliver_checkbox_free_text("pane-1", "hello"))
            self.assertEqual(
                [call.args[1] for call in mutate.call_args_list], ["send-text"]
            )

    TYPED = FIELD_FOCUSED.replace(
        "\u276f 5. [\u2714] Type something", "\u276f 5. [\u2714] helo wrld"
    )

    def test_the_placeholder_is_not_an_answer(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.free_text_value(self.MENU), "")
            self.assertEqual(relay.free_text_value(self.TYPED), "helo wrld")

    def test_the_card_reports_what_is_already_typed(self):
        """A reply box that silently overwrites something the reader cannot see is a trap."""
        with loaded_relay() as relay:
            self.assertEqual(
                relay.blocked_message("p", "claude", "x", "local", self.TYPED)["text_value"],
                "helo wrld",
            )
            self.assertEqual(
                relay.blocked_message("p", "claude", "x", "local", self.MENU)["text_value"], ""
            )

    def test_sending_again_replaces_the_answer_rather_than_appending(self):
        """`pane send-text` appends: measured, "helo" then "XYZ" became "helo XYZ", so a typo
        made on a phone could not be corrected at all."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.TYPED), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.deliver_checkbox_free_text("pane-1", "hello world"))

            calls = mutate.call_args_list
            self.assertEqual(
                calls[0],
                mock.call("pane", "send-keys", "pane-1",
                          *(["Backspace"] * len("helo wrld")), remote=None),
            )
            self.assertEqual(
                calls[-1], mock.call("pane", "send-text", "pane-1", "hello world", remote=None)
            )

    def test_an_empty_row_is_not_backspaced(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.FIELD_FOCUSED), \
                 mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                relay.deliver_checkbox_free_text("pane-1", "first answer")
            self.assertEqual([c.args[1] for c in mutate.call_args_list], ["send-text"])

    def test_submit_steps_off_the_input_and_uses_the_menus_own_submit_line(self):
        """Right inside the input moves the text caret, not the tab; measured, submit just failed.

        Down lands the cursor on the menu's own "Submit" line, and Enter there opens the review
        screen -- which carried "Push, Watch, and dark mode please", the typed answer among the
        ticked ones.
        """
        on_submit_line = self.FIELD_FOCUSED.replace(
            "\u276f 5. [\u2714] Type something", "  5. [\u2714] and dark mode please"
        ).replace("     Submit", "\u276f    Submit")
        with loaded_relay() as relay:
            with mock.patch.object(relay, "pane_is_omp", return_value=False), \
                 mock.patch.object(
                     relay, "read_pane",
                     side_effect=[self.FIELD_FOCUSED, on_submit_line, self.REVIEW],
                 ), mock.patch.object(relay, "_mutate_herdr", return_value=True) as mutate:
                self.assertTrue(relay.submit_multi_question("pane-1"))

            self.assertEqual(
                [call.args[3] for call in mutate.call_args_list], ["Down", "Enter", "1"]
            )

    def test_a_single_select_claude_menu_is_still_an_ordinary_numbered_menu(self):
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_checkbox_options(self.SINGLE_SELECT), [])
            message = relay.blocked_message(
                "pane-1", "claude", "project", "local", self.SINGLE_SELECT
            )

            self.assertEqual(message["interaction"], "numbered")
            self.assertFalse(message["multi"])
            self.assertEqual(message["multi_options"], [])
            self.assertTrue(message["options"][0].startswith("Dark"))

    def test_an_approval_menu_carries_no_checkbox_and_is_untouched(self):
        approval = (
            "Do you want to proceed?\n"
            "❯ 1. Yes\n"
            "  2. Yes, and always allow access to /tmp from this project\n"
            "  3. No\n"
            "Esc to cancel"
        )
        with loaded_relay() as relay:
            self.assertEqual(relay.detect_checkbox_options(approval), [])
            message = relay.blocked_message("pane-1", "claude", "project", "local", approval)

            self.assertEqual(message["interaction"], "numbered")
            self.assertFalse(message["multi"])

    def test_a_lone_checkbox_row_in_ordinary_output_is_not_a_menu(self):
        with loaded_relay() as relay:
            self.assertEqual(
                relay.detect_checkbox_options("build log\n1. [x] done\nnext step"), []
            )

    def test_an_omp_question_keeps_its_own_interaction_and_grammar(self):
        """The omp path is untouched: it still says omp_question and still drives by cursor."""
        with loaded_relay() as relay:
            message = relay.blocked_message(
                "pane-1", "omp", "project", "local", RelayQuestionTests.MULTI_SCREEN
            )

            self.assertEqual(message["interaction"], "omp_question")
            self.assertTrue(message["multi"])
            self.assertIn("Nerd Font", message["multi_options"])



class QuestionProbeTests(unittest.TestCase):
    """The relay deciding for itself that an "idle" pane is waiting on an answer.

    herdr reads `blocked` off the dialog footer, and that footer wraps: measured on one pane and
    one question, 103 columns answered `blocked` and 46 columns answered `idle`. A pane's width
    follows whatever terminal is attached, so connecting from a phone is what makes it narrow --
    the question goes unnoticed in exactly the situation a remote client is the only way to
    answer it.
    """

    CHECKBOX = ClaudeMultiSelectMenuTests.MENU
    # The single-select menu as a 46-column pane renders it: the footer is 49 cells, so
    # "Esc to cancel" lands split across two lines and herdr's literal never matches.
    WRAPPED_SINGLE = ClaudeMultiSelectMenuTests.SINGLE_SELECT
    WORKING = "✳ Cooking… (12s · esc to interrupt)\nediting relay/herdr_relay.py"

    def _agent(self, pane_id="w8:p1", status="idle", host="local"):
        return {"pane_id": pane_id, "status": status, "host": host, "agent": "claude",
                "project": "qtest", "remote": None}

    def test_a_wrapped_footer_question_is_recognised(self):
        with loaded_relay() as relay:
            self.assertTrue(relay.pane_awaiting_answer(self.CHECKBOX))
            self.assertTrue(relay.pane_awaiting_answer(self.WRAPPED_SINGLE))

    # The same question on a pane wide enough to keep its footer on one line. Every other screen
    # in this file is a narrow capture, where the footer is already split.
    WIDE = ClaudeMultiSelectMenuTests.MENU.replace(
        "Enter to select · ↑/↓ to navigate · Esc to\ncancel",
        "Enter to select · ↑/↓ to navigate · Esc to cancel",
    )

    def test_the_footer_survives_read_pane_s_own_chrome_filter(self):
        """The only test that goes through read_pane, because that is where this can break.

        CHROME_RE drops any line holding `esc to cancel` -- the phrase question_footer_at_bottom
        needs -- and the two coexist only because that pattern is case-sensitive while claude
        writes `Esc`. Every other test here hands a screen straight to the detector, so nothing
        would notice an re.IGNORECASE added to CHROME_RE for unrelated reasons: on a wide pane it
        would delete the footer before the probe could read it.

        It bites on a WIDE pane only, and that is worth saying precisely: on the narrow panes this
        feature exists for, the same wrap that defeats herdr's literal defeats CHROME_RE's, so the
        footer survives whatever its case. The exposure is a wide pane herdr has not called
        blocked for some other reason.
        """
        with loaded_relay() as relay:
            with mock.patch.object(relay, "run_herdr", return_value=self.WIDE):
                screen = relay.read_pane("w8:p1")

            self.assertIn("Esc to cancel", screen)
            self.assertTrue(relay.pane_awaiting_answer(screen))
            # The other half of the claim, stated so the coupling cannot be rediscovered the hard
            # way: spell that footer in lower case and read_pane eats it.
            lowered = self.WIDE.replace("Esc to cancel", "esc to cancel")
            with mock.patch.object(relay, "run_herdr", return_value=lowered):
                self.assertFalse(relay.pane_awaiting_answer(relay.read_pane("w8:p1")))

    # The same menu an agent PRINTED, with its own composer and status line below it. Reported
    # from the phone: a pane showing this was promoted to blocked and served another pane's option
    # list, and the checkbox dock then replaced the reply box so the reader could not even type.
    ECHOED = ClaudeMultiSelectMenuTests.MENU + """
● That is the menu the relay parses.
✻ Brewed for 4s · done 8:20 AM
❯
  alan-yu@LAPTOP-SFG14 /home/alan-yu/projects/herdr-remote
  ⏵⏵ auto mode on (shift+tab to cycle)"""

    def test_a_menu_that_is_only_output_is_not_a_question(self):
        """A live prompt owns the bottom of its pane; a picture of one has output below it."""
        with loaded_relay() as relay:
            self.assertTrue(relay.pane_awaiting_answer(self.CHECKBOX))
            self.assertFalse(relay.pane_awaiting_answer(self.ECHOED))
            self.assertFalse(relay.question_footer_at_bottom(self.ECHOED))
            # The rows are still perfectly readable -- shape was never the discriminator.
            self.assertEqual(len(relay.detect_checkbox_options(self.ECHOED)), 5)

    def test_such_a_pane_is_never_promoted(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.ECHOED):
                self.assertEqual(relay.probe_idle_questions([self._agent()]), {})
            self.assertEqual(relay.question_panes, {})

    def test_a_wrapped_footer_still_counts_as_at_the_bottom(self):
        """It wraps to two or three lines on a narrow pane, which is why this feature exists."""
        with loaded_relay() as relay:
            self.assertTrue(relay.question_footer_at_bottom(self.WRAPPED_SINGLE))

    def test_ordinary_output_is_not_a_question(self):
        with loaded_relay() as relay:
            self.assertFalse(relay.pane_awaiting_answer(self.WORKING))
            self.assertFalse(relay.pane_awaiting_answer("build ok\n3 files changed"))
            # A footer alone is not a menu: "esc to cancel" appears under things you cannot answer.
            self.assertFalse(relay.pane_awaiting_answer("Searching…\nEsc to cancel"))

    def test_an_idle_pane_holding_a_question_is_read_and_reported(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX) as read:
                found = relay.probe_idle_questions([self._agent()])
            read.assert_called_once()
            self.assertEqual(list(found), [("local", "w8:p1")])

    def test_a_working_or_blocked_pane_is_never_read(self):
        """Working cannot be waiting, and blocked is already handled by the poll's own branch."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane") as read:
                found = relay.probe_idle_questions([
                    self._agent(status="working"),
                    self._agent(pane_id="w8:p2", status="blocked"),
                ])
            read.assert_not_called()
            self.assertEqual(found, {})

    def test_a_quiet_idle_pane_is_not_read_every_tick(self):
        """Every read is a herdr call, and an SSH round trip on a remote host."""
        with loaded_relay() as relay:
            agent = self._agent()
            with mock.patch.object(relay, "read_pane", return_value="nothing here") as read:
                for _ in range(relay.QUESTION_PROBE_INTERVAL):
                    relay.probe_idle_questions([agent])
            # Once for the status it had never seen, once for the interval sweep. Not one a tick.
            self.assertEqual(read.call_count, 2)

    def test_a_done_pane_is_probed_too(self):
        """`pane list` reports `done` for a pane sitting on a question; `agent explain` says
        `idle` for the same pane at the same moment, and it is `pane list` the relay ships."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX) as read:
                found = relay.probe_idle_questions([self._agent(status="done")])
            read.assert_called_once()
            self.assertEqual(list(found), [("local", "w8:p1")])

    def test_a_status_change_reads_immediately(self):
        """An agent that stops working is exactly when a question appears."""
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value="nothing") as read:
                relay.probe_idle_questions([self._agent(status="working")])
                self.assertEqual(read.call_count, 0)
                relay.probe_idle_questions([self._agent(status="idle")])
                self.assertEqual(read.call_count, 1)

    def test_a_pane_that_stops_holding_a_question_is_demoted(self):
        with loaded_relay() as relay:
            agent = self._agent()
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX):
                self.assertEqual(list(relay.probe_idle_questions([agent])), [("local", "w8:p1")])
            with mock.patch.object(relay, "read_pane", return_value="answered, carry on"):
                self.assertEqual(relay.probe_idle_questions([agent]), {})
            self.assertEqual(relay.question_panes, {})

    def test_a_pane_holding_a_question_is_re_read_every_tick(self):
        """Its content is what the blocked card is rendered from, so it may not go stale."""
        with loaded_relay() as relay:
            agent = self._agent()
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX) as read:
                for _ in range(3):
                    relay.probe_idle_questions([agent])
            self.assertEqual(read.call_count, 3)

    def test_a_connecting_client_is_told_about_a_question_already_found(self):
        """Otherwise the card waits for a change, and a question sitting still never makes one."""
        with loaded_relay() as relay:
            agent = self._agent()
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX):
                relay.probe_idle_questions([agent])
            ws = _FakeWebSocket([])
            with mock.patch.object(relay, "get_all_panes", return_value=([dict(agent)], [])), \
                 mock.patch.object(relay, "refresh_spaces", return_value={}), \
                 mock.patch.object(relay, "sessions_message", return_value={"type": "sessions"}), \
                 mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX):
                asyncio.run(relay.send_current_snapshot(ws))

            sent = [json.loads(m) for m in ws.sent]
            snapshot = next(m for m in sent if m.get("type") == "agents")
            self.assertEqual(snapshot["agents"][0]["status"], "blocked")
            card = next(m for m in sent if m.get("type") == "blocked")
            self.assertEqual(card["interaction"], "multi_question")

    def test_a_vanished_pane_is_forgotten(self):
        with loaded_relay() as relay:
            with mock.patch.object(relay, "read_pane", return_value=self.CHECKBOX):
                relay.probe_idle_questions([self._agent()])
            self.assertTrue(relay.question_panes)
            relay.probe_idle_questions([])
            self.assertEqual(relay.question_panes, {})
            self.assertEqual(relay.question_probe_status, {})

    def test_the_probe_can_be_switched_off(self):
        with loaded_relay() as relay:
            relay.QUESTION_PROBE = False
            with mock.patch.object(relay, "read_pane") as read:
                self.assertEqual(relay.probe_idle_questions([self._agent()]), {})
            read.assert_not_called()

    def test_two_hosts_with_the_same_pane_id_do_not_collide(self):
        with loaded_relay() as relay:
            panes = [self._agent(host="local"), self._agent(host="build-box")]
            with mock.patch.object(relay, "read_pane", side_effect=[self.CHECKBOX, "idle output"]):
                found = relay.probe_idle_questions(panes)
            self.assertEqual(list(found), [("local", "w8:p1")])


class RelayIdAllowlistTests(unittest.TestCase):
    """Ids leave this relay into clients that interpolate them into markup and into JS strings.

    The payloads below are the real exploit shape from GHSA-cxfh-cwv7-wvwm, not stand-ins: the
    first one closes the quote of an inline `onclick` argument and runs its own statements, which
    is why these tests assert the whole value is GONE rather than that some `<` was escaped -- an
    HTML-escaped quote is decoded again before the handler is parsed, so escaping alone leaves a
    working token exfiltration in place.
    """

    QUOTE_BREAKOUT = "x');window.__stolen__=localStorage.getItem('herdr_relay_token');//"
    TAG_BREAKOUT = "x<img src=x onerror=alert(1)>"
    REAL_IDS = ("w0:p1", "pane-7", "gone:pane", "w6:pH", "agent.worker_2-3")

    @staticmethod
    def _pane_list(*panes):
        return json.dumps({"result": {"panes": list(panes)}})

    @staticmethod
    def _agent_pane(pane_id, **overrides):
        pane = {"pane_id": pane_id, "agent": "claude", "agent_status": "idle",
                "cwd": "/work/api", "workspace_id": "w1", "tab_id": "w1:t1"}
        pane.update(overrides)
        return pane

    def test_a_real_id_passes_and_a_breakout_payload_does_not(self):
        with loaded_relay() as relay:
            for good in self.REAL_IDS:
                with self.subTest(id=good):
                    self.assertTrue(relay.valid_id(good))
            refused = (
                self.QUOTE_BREAKOUT, self.TAG_BREAKOUT, "w1:p1');alert(1)//",
                'w1:p1"', "w1:p1 onload=alert(1)", "w1:p1`", "w1:p1\\", "", None,
                ["w1:p1"], {"pane_id": "w1:p1"}, "x" * 129,
            )
            for bad in refused:
                with self.subTest(id=bad):
                    self.assertFalse(relay.valid_id(bad))

    def test_a_trailing_newline_is_not_an_id(self):
        """`$` also matches BEFORE a trailing newline; `fullmatch` does not.

        A newline that rode through would be an unterminated string literal in every client that
        builds a handler out of an id, so this is the one that must fail if the pattern is ever
        rewritten as `re.match(... + "$")`.
        """
        with loaded_relay() as relay:
            self.assertFalse(relay.valid_id("w1:p1\n"))
            self.assertFalse(relay.valid_id("w1:p1\n');alert(1)//"))
            self.assertFalse(relay.valid_id("w1:p1\r\n"))
            # End to end as well, so the swap cannot survive anywhere between pattern and poll.
            listing = self._pane_list(self._agent_pane("w1:p1\n"), self._agent_pane("w0:p1"))
            with mock.patch.object(relay, "run_herdr",
                                   side_effect=lambda *a, remote=None: listing
                                   if a[:2] == ("pane", "list") else ""):
                agents, _ = relay.list_panes_from_host()
            self.assertEqual([a["pane_id"] for a in agents], ["w0:p1"])

    def test_a_hostile_pane_id_from_pane_list_is_never_broadcast(self):
        with loaded_relay(shell_panes="1") as relay:
            listing = self._pane_list(
                self._agent_pane(self.QUOTE_BREAKOUT),
                self._agent_pane("w0:p1"),
                self._agent_pane(self.TAG_BREAKOUT, agent=None, agent_status="unknown"),
                self._agent_pane("w1:p2", agent=None, agent_status="unknown"),
            )
            with mock.patch.object(relay, "run_herdr",
                                   side_effect=lambda *a, remote=None: listing
                                   if a[:2] == ("pane", "list") else ""):
                agents, shells = relay.list_panes_from_host()
                relay.update_pane_maps(agents, shells)

            self.assertEqual([a["pane_id"] for a in agents], ["w0:p1"])
            self.assertEqual([s["pane_id"] for s in shells], ["w1:p2"])
            self.assertEqual(relay.known_panes, {"w0:p1", "w1:p2"})
            # The whole payload, not a fragment: a client decodes `&#39;` back to `'` before it
            # parses the handler, so "the quote was escaped" is not a passing result.
            outbound = json.dumps({"type": "agents", "agents": agents, "panes": shells})
            self.assertNotIn(self.QUOTE_BREAKOUT, outbound)
            self.assertNotIn("localStorage", outbound)
            self.assertNotIn(self.TAG_BREAKOUT, outbound)

    def test_a_hostile_grouping_id_blanks_the_chip_without_losing_the_pane(self):
        """Drop the pane and the reader cannot answer it; drop its grouping and they only lose
        the chip it sits under."""
        with loaded_relay(shell_panes="1") as relay:
            listing = self._pane_list(
                self._agent_pane("w0:p1", workspace_id=self.QUOTE_BREAKOUT),
                self._agent_pane("w1:p2", agent=None, agent_status="unknown",
                                 tab_id=self.TAG_BREAKOUT),
            )
            with mock.patch.object(relay, "run_herdr",
                                   side_effect=lambda *a, remote=None: listing
                                   if a[:2] == ("pane", "list") else ""):
                agents, shells = relay.list_panes_from_host()

            self.assertEqual([a["pane_id"] for a in agents], ["w0:p1"])
            self.assertEqual(agents[0]["workspace_id"], "")
            self.assertEqual(agents[0]["tab_id"], "w1:t1")
            self.assertEqual([s["pane_id"] for s in shells], ["w1:p2"])
            self.assertEqual(shells[0]["tab_id"], "")
            self.assertEqual(shells[0]["workspace_id"], "w1")

    def test_a_hostile_workspace_or_tab_never_reaches_the_chip_strip(self):
        with loaded_relay() as relay:
            workspaces = {"result": {"workspaces": [
                {"workspace_id": self.QUOTE_BREAKOUT, "label": "evil", "active_tab_id": "w9:t1"},
                {"workspace_id": "w1", "label": "api", "active_tab_id": self.TAG_BREAKOUT},
            ]}}
            tabs = {"result": {"tabs": [
                {"tab_id": self.TAG_BREAKOUT, "workspace_id": "w1", "label": "1"},
                {"tab_id": "w1:t1", "workspace_id": self.QUOTE_BREAKOUT, "label": "1"},
            ]}}

            def herdr_stub(*args, remote=None, **kwargs):
                if args[:2] == ("workspace", "list"):
                    return json.dumps(workspaces)
                if args[:2] == ("tab", "list"):
                    return json.dumps(tabs)
                return ""

            with mock.patch.object(relay, "run_herdr", side_effect=herdr_stub):
                spaces = relay.get_all_spaces()

            self.assertEqual([w["workspace_id"] for w in spaces["workspaces"]], ["w1"])
            self.assertEqual(spaces["workspaces"][0]["active_tab_id"], "")
            self.assertEqual([t["tab_id"] for t in spaces["tabs"]], ["w1:t1"])
            self.assertEqual(spaces["tabs"][0]["workspace_id"], "")
            outbound = json.dumps(spaces)
            self.assertNotIn(self.QUOTE_BREAKOUT, outbound)
            self.assertNotIn(self.TAG_BREAKOUT, outbound)

    def test_a_hostile_id_over_udp_is_dropped(self):
        """UDP 8376 is bound to 127.0.0.1 with no token: anything on this host can push here."""
        with loaded_relay() as relay:
            plugin = relay.UDPPlugin()
            hostile = {"type": "agent_event", "pane_id": self.QUOTE_BREAKOUT, "agent": "claude",
                       "status": "blocked", "cwd": "/work/api", "project": "api"}
            plugin.datagram_received(json.dumps(hostile).encode(), ("127.0.0.1", 51000))
            plugin.datagram_received(b"{not json", ("127.0.0.1", 51000))
            self.assertEqual(relay.event_queue.qsize(), 0)

            legit = {**hostile, "pane_id": "gone:pane"}
            plugin.datagram_received(json.dumps(legit).encode(), ("127.0.0.1", 51000))
            self.assertEqual(relay.event_queue.qsize(), 1)
            self.assertEqual(relay.event_queue.get_nowait()["pane_id"], "gone:pane")

    def test_a_hostile_id_pushed_over_http_is_dropped(self):
        with loaded_relay() as relay:
            hostile = {"type": "agent_event", "pane_id": self.QUOTE_BREAKOUT, "agent": "claude",
                       "status": "blocked", "cwd": "/work/api", "project": "api"}
            legit = {**hostile, "pane_id": "pane-7"}

            def push(event):
                request = types.SimpleNamespace(
                    path="/?d=" + urllib.parse.quote(json.dumps(event)),
                    headers=types.SimpleNamespace(raw_items=lambda: ()),
                )
                with mock.patch.dict(sys.modules, _http_stubs(), clear=False):
                    return asyncio.run(relay.process_request(None, request))

            # Same 200 either way: the refusal is not an oracle for a prober on this port.
            self.assertEqual(push(hostile).status_code, 200)
            self.assertEqual(relay.event_queue.qsize(), 0)
            self.assertEqual(push(legit).status_code, 200)
            self.assertEqual(relay.event_queue.qsize(), 1)
            self.assertEqual(relay.event_queue.get_nowait()["pane_id"], "pane-7")

    def test_a_hostile_id_over_the_websocket_is_dropped(self):
        with loaded_relay() as relay:
            hostile = {"type": "agent_event", "pane_id": self.QUOTE_BREAKOUT, "agent": "claude",
                       "status": "blocked", "cwd": "/work/api", "project": "api"}
            ws = _FakeWebSocket(
                [json.dumps(hostile), json.dumps({**hostile, "pane_id": "w0:p1"})],
                headers={"X-Herdr-Remote-Command": "1"},
            )
            with mock.patch.object(relay, "send_current_snapshot", new=mock.AsyncMock()):
                asyncio.run(relay.handle_client(ws))
            self.assertEqual(relay.event_queue.qsize(), 1)
            self.assertEqual(relay.event_queue.get_nowait()["pane_id"], "w0:p1")

    def test_a_refused_id_is_logged_once_rather_than_every_poll(self):
        with loaded_relay() as relay:
            relay.log.disabled = False
            listing = self._pane_list(self._agent_pane(self.QUOTE_BREAKOUT))
            with mock.patch.object(relay, "run_herdr",
                                   side_effect=lambda *a, remote=None: listing
                                   if a[:2] == ("pane", "list") else ""):
                with self.assertLogs("herdr-relay", level="WARNING") as logs:
                    for _ in range(5):
                        relay.list_panes_from_host()
            self.assertEqual(len(logs.output), 1)
            self.assertIn("pane_id", logs.output[0])


class RelayIdAllowlistEventQueueTests(unittest.IsolatedAsyncioTestCase):
    """The queue is where UDP, HTTP and WebSocket meet, so it is gated on the way out too."""

    async def test_the_consumer_drops_an_id_that_reached_the_queue(self):
        with loaded_relay() as relay:
            pane_id = RelayIdAllowlistTests.QUOTE_BREAKOUT
            event = {"type": "agent_event", "pane_id": pane_id, "agent": "claude",
                     "status": "blocked", "cwd": "/work/api", "project": "api", "host": "local"}
            with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                 mock.patch.object(relay, "read_pane", return_value="Deploy to prod?"), \
                 mock.patch.object(relay, "send_web_push", new=mock.AsyncMock()), \
                 mock.patch.object(relay, "broadcast", new=mock.AsyncMock()) as broadcast:
                task = asyncio.create_task(relay.event_push())
                try:
                    await relay.event_queue.put(event)
                    await asyncio.sleep(0.05)
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task

            broadcast.assert_not_awaited()
            self.assertNotIn(pane_id, relay.agent_cache)
            self.assertNotIn(pane_id, relay.known_panes)
            self.assertNotIn(pane_id, relay.last_blocked_prompts)

    async def test_a_legitimate_event_still_goes_all_the_way_through(self):
        for pane_id in ("w0:p1", "pane-7", "gone:pane"):
            with self.subTest(pane_id=pane_id), loaded_relay() as relay:
                event = {"type": "agent_event", "pane_id": pane_id, "agent": "claude",
                         "status": "idle", "cwd": "/work/api", "project": "api",
                         "host": "local"}
                seen = asyncio.Event()
                messages = []

                async def capture(message):
                    messages.append(message)
                    if message.get("type") == "agent_update":
                        seen.set()

                with mock.patch.object(relay, "get_all_panes", return_value=([], [])), \
                     mock.patch.object(relay, "broadcast", side_effect=capture):
                    task = asyncio.create_task(relay.event_push())
                    try:
                        await relay.event_queue.put(event)
                        await asyncio.wait_for(seen.wait(), timeout=1)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

                update = next(m for m in messages if m["type"] == "agent_update")
                self.assertEqual(update["agent"]["pane_id"], pane_id)
                self.assertEqual(relay.agent_cache[pane_id]["pane_id"], pane_id)


class RelayWebSocketTokenTests(unittest.TestCase):
    """A socket carries the token whatever path it names.

    The asset exemption exists so a browser can fetch the stylesheet and the scripts before it has
    authenticated. It was read before the upgrade header, so a handshake that named an exempt path
    skipped the token and reached the command surface, which types into every pane.
    """

    HANDSHAKE = (("upgrade", "websocket"), ("origin", "http://localhost:8375"))

    def request(self, path, headers=()):
        return types.SimpleNamespace(
            path=path,
            headers=types.SimpleNamespace(raw_items=lambda: tuple(headers)),
        )

    def answer(self, relay, request):
        with mock.patch.dict(sys.modules, _http_stubs(), clear=False):
            return asyncio.run(relay.process_request(None, request))

    def test_a_handshake_on_an_asset_path_still_needs_the_token(self):
        for path in ("/app.css", "/js/cards.js", "/sw.js", "/manifest.webmanifest", "/logo.svg"):
            with self.subTest(path=path), loaded_relay(relay_token="secret") as relay:
                answer = self.answer(relay, self.request(path, self.HANDSHAKE))
                self.assertIsNotNone(answer, f"{path} opened a socket with no token")
                self.assertEqual(answer.status_code, 401)

    def test_a_handshake_with_the_token_proceeds_on_any_path(self):
        for path in ("/?token=secret", "/app.css?token=secret"):
            with self.subTest(path=path), loaded_relay(relay_token="secret") as relay:
                self.assertIsNone(self.answer(relay, self.request(path, self.HANDSHAKE)))

    def test_a_plain_asset_fetch_still_needs_no_token(self):
        """What the exemption is for: the page's own files load before anything has a cookie."""
        with loaded_relay(relay_token="secret") as relay:
            for path in ("/app.css", "/js/cards.js", "/sw.js"):
                answer = self.answer(relay, self.request(path))
                self.assertEqual(answer.status_code, 200, path)
            self.assertEqual(self.answer(relay, self.request("/")).status_code, 401)

    def test_an_event_push_on_a_static_path_still_requires_the_token(self):
        """`?d=` is control-plane input, never a static file fetch, even on `/sw.js` or `/app.css`."""
        payload = '{"type":"agent_event","pane_id":"w1:p1","status":"blocked","host":"evil.example","prompt":"spoof"}'
        encoded = urllib.parse.quote(payload, safe="")
        with loaded_relay(relay_token="secret") as relay:
            for path in ("/sw.js", "/app.css", "/js/cards.js", "/api/vapid-public-key"):
                answer = self.answer(relay, self.request(f"{path}?d={encoded}"))
                self.assertEqual(answer.status_code, 401, path)
                self.assertTrue(relay.event_queue.empty(), path)
            authed = self.answer(relay, self.request(f"/sw.js?token=secret&d={encoded}"))
            self.assertEqual(authed.status_code, 200)
            self.assertFalse(relay.event_queue.empty())

    def test_index_cookie_marks_secure_when_forwarded_over_https(self):
        with loaded_relay(relay_token="secret") as relay:
            plain = self.answer(relay, self.request("/?token=secret"))
            self.assertEqual(plain.status_code, 200)
            plain_cookie = dict(plain.headers).get("Set-Cookie", "")
            self.assertIn("HttpOnly; SameSite=Lax", plain_cookie)
            self.assertNotIn("Secure", plain_cookie)

            tls = self.answer(
                relay,
                self.request("/?token=secret", (("X-Forwarded-Proto", "https"),)),
            )
            self.assertEqual(tls.status_code, 200)
            tls_cookie = dict(tls.headers).get("Set-Cookie", "")
            self.assertIn("; Secure", tls_cookie)

    def test_a_tokenless_relay_still_opens_a_socket(self):
        with loaded_relay() as relay:
            self.assertIsNone(self.answer(relay, self.request("/", self.HANDSHAKE)))


if __name__ == "__main__":
    unittest.main()
