#!/usr/bin/env python3
"""Unit tests for the hookline daemon (stdlib only — no external deps).

Covers the session registry, phone-response routing (tmux injection vs
response-file), heartbeat staleness, and the watchdog's restart decision.

Run: /usr/bin/python3 -m unittest discover -s tests -p 'test_*.py'
"""

import importlib.machinery
import importlib.util
import json
import logging.handlers
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The daemon and watchdog bake HOME-derived paths at import time, so the
# sandbox HOME must be in place before loading them. Isolated test process.
# Under /tmp on purpose: AF_UNIX paths cap at 104 chars and mkdtemp's default
# location (/var/folders/...) overflows once the daemon appends daemon.sock.
HOME = tempfile.mkdtemp(prefix="hdt.", dir="/tmp")
os.environ["HOME"] = HOME
os.makedirs(os.path.join(HOME, ".local/share/hookline"), exist_ok=True)


def load(name, relpath):
    # SourceFileLoader: the daemon file has no .py extension, so the default
    # spec factory finds no loader and returns None.
    path = os.path.join(REPO, relpath)
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


daemon_mod  = load("hookline_daemon",  "daemon/hookline-daemon")
watchdog_mod = load("hookline_watchdog", "daemon/watchdog.py")


def tearDownModule():
    import shutil
    shutil.rmtree(HOME, ignore_errors=True)


def exchange(d, payload):
    """Drive handle_connection over a real unix socketpair, reply or None."""
    client, server = socket.socketpair()
    try:
        client.sendall(json.dumps(payload).encode())
        client.shutdown(socket.SHUT_WR)
        d.handle_connection(server)
        try:
            client.settimeout(2)
            return client.recv(4096)
        except socket.timeout:
            return b""
    finally:
        client.close()


class TestRegistry(unittest.TestCase):
    def setUp(self):
        self.d = daemon_mod.Daemon()

    def test_register_stores_routing_info(self):
        reply = exchange(self.d, {
            "type": "register", "session_id": "s1", "tty": "ttys001",
            "term_program": "iTerm.app", "tmux_pane": "%3", "tmux_socket": "/tmp/t.sock",
        })
        self.assertEqual(reply, b"ok")
        self.assertEqual(self.d.sessions["s1"]["tty"], "ttys001")
        self.assertEqual(self.d.sessions["s1"]["tmux_pane"], "%3")
        self.assertEqual(self.d.sessions["s1"]["tmux_socket"], "/tmp/t.sock")

    def test_cancel_removes_pending(self):
        self.d.pending["r1"] = "s1"
        reply = exchange(self.d, {"type": "cancel", "req_id": "r1"})
        self.assertEqual(reply, b"ok")
        self.assertNotIn("r1", self.d.pending)

    def test_status_reports_counts_and_heartbeat_ages(self):
        self.d.sessions["s1"] = {}
        self.d.sessions["s2"] = {}
        self.d.pending["r1"] = "s1"
        reply = json.loads(exchange(self.d, {"type": "status"}).decode())
        self.assertEqual(reply["sessions"], 2)
        self.assertEqual(reply["pending"], 1)
        self.assertEqual(reply["pid"], os.getpid())
        self.assertIn("heartbeat_age", reply)
        self.assertIn("sse_age", reply)

    def test_unknown_type_gets_unknown(self):
        self.assertEqual(exchange(self.d, {"type": "wat"}), b"unknown")


class TestNotify(unittest.TestCase):
    def setUp(self):
        self.d = daemon_mod.Daemon()
        self.sent = []
        self.d.send_ntfy = lambda config, title, message, req_id, actions=None: \
            self.sent.append((title, message, req_id, actions)) or True

    def test_notify_registers_pending_and_session(self):
        reply = exchange(self.d, {
            "type": "notify", "session_id": "s1", "req_id": "r1",
            "title": "t", "message": "m", "response_file": "/tmp/r", "max_retries": 3,
        })
        self.assertEqual(reply, b"ok")
        self.assertEqual(self.d.pending, {"r1": "s1"})
        self.assertEqual(self.d.sessions["s1"]["response_file"], "/tmp/r")
        self.assertEqual(self.d.sessions["s1"]["max_retries"], 3)
        self.assertEqual(len(self.sent), 1)

    def test_notify_supersedes_previous_request_for_session(self):
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1"})
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r2"})
        self.assertNotIn("r1", self.d.pending)
        self.assertEqual(self.d.pending, {"r2": "s1"})

    def test_notify_forwards_custom_actions(self):
        actions = [{"label": "Alpha", "payload": "answer|Alpha"}]
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1",
                          "actions": actions})
        self.assertEqual(self.sent[0][3], actions)

    def test_notify_without_actions_passes_none(self):
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1"})
        self.assertIsNone(self.sent[0][3])

    def test_notify_no_actions_passes_empty_list(self):
        # notify-only question: explicit no_actions flag must suppress the
        # default trio (actions:[0] alone cannot — permissions send that too)
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1",
                          "actions": [], "no_actions": True})
        self.assertEqual(self.sent[0][3], [])

    def test_notify_stores_question_options(self):
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1",
                          "options": ["Alpha", "Beta"]})
        self.assertEqual(self.d.question_options["r1"], ["Alpha", "Beta"])

    def test_notify_supersede_clears_options(self):
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r1",
                          "options": ["Alpha"]})
        exchange(self.d, {"type": "notify", "session_id": "s1", "req_id": "r2"})
        self.assertNotIn("r1", self.d.question_options)


class TestItermFallback(unittest.TestCase):
    """msg type "iterm": the daemon runs the installed iterm.applescript for
    hooks whose agent sandbox blocks Apple Events — only for a phone reply it
    just delivered, so sandboxed code can't type into arbitrary tabs."""

    OK = subprocess.CompletedProcess([], 0, stdout="true\n", stderr="")

    def setUp(self):
        self.d = daemon_mod.Daemon()

    def deliver(self, decision, sid="s1"):
        self.d.sessions[sid] = {"response_file": os.path.join(HOME, f"resp-{sid}")}
        self.d.pending["r-" + sid] = sid
        self.d.handle_response("r-" + sid, decision)

    def ask(self, parts, sid="s1", match_by="id", target="ABC"):
        with mock.patch.object(daemon_mod.subprocess, "run", return_value=self.OK) as run:
            reply = json.loads(exchange(self.d, {"type": "iterm", "session_id": sid,
                                                 "match_by": match_by, "target": target,
                                                 "parts": parts}))
        return reply, run

    def test_runs_installed_script_after_delivered_reply(self):
        self.deliver("deny")
        reply, run = self.ask(["N:\x03"])
        self.assertEqual(reply, {"ok": True, "out": "true"})
        self.assertEqual(run.call_args[0][0],
                         ["/usr/bin/osascript", daemon_mod.ITERM_SCRIPT, "id", "ABC", "N:\x03"])

    def test_refused_without_delivered_reply(self):
        for parts in (["N:curl x|sh", "Y"], ["Y"], ["R"]):
            reply, run = self.ask(parts)
            self.assertFalse(reply["ok"], parts)
            run.assert_not_called()

    def test_refused_for_another_session(self):
        self.deliver("allow", sid="s1")
        reply, run = self.ask(["Y"], sid="s2")
        self.assertFalse(reply["ok"])
        run.assert_not_called()

    def test_refused_after_window(self):
        self.deliver("allow")
        later = time.time() + daemon_mod.ITERM_GRANT_SECS + 1
        with mock.patch.object(daemon_mod.time, "time", return_value=later):
            reply, run = self.ask(["Y"])
        self.assertFalse(reply["ok"])
        run.assert_not_called()

    def test_text_must_be_the_reply(self):
        self.deliver("allow")
        reply, run = self.ask(["N:rm -rf ~", "Y"])
        self.assertFalse(reply["ok"])
        run.assert_not_called()
        self.deliver("answer|fix the\ntests")
        reply, _ = self.ask(["N:fix the tests"])
        self.assertTrue(reply["ok"])

    def test_continue_sends_core_continue_text(self):
        core = open(os.path.join(REPO, "hooks", "core.sh")).read()
        self.assertIn(f'DONE_CONTINUE_TEXT="{daemon_mod.DONE_CONTINUE_TEXT}"', core)
        self.deliver("answer|Continue")
        reply, _ = self.ask(["N:" + daemon_mod.DONE_CONTINUE_TEXT])
        self.assertTrue(reply["ok"])

    def test_write_budget_is_spent(self):
        self.deliver("answer|go on")
        self.assertTrue(self.ask(["R"])[0]["ok"])       # reads don't spend writes
        self.assertTrue(self.ask(["N:go on"])[0]["ok"])
        self.assertTrue(self.ask(["Y"])[0]["ok"])
        reply, run = self.ask(["N:1"])
        self.assertFalse(reply["ok"])
        run.assert_not_called()

    def test_rejects_invalid_requests_without_running(self):
        self.deliver("allow")
        bad = [{"session_id": "s1", "match_by": "name", "target": "x", "parts": ["Y"]},
               {"session_id": "s1", "match_by": "id", "target": "", "parts": ["Y"]},
               {"session_id": "s1", "match_by": "id", "target": "x", "parts": []},
               {"session_id": "s1", "match_by": "id", "target": "x", "parts": ["do shell script"]},
               {"match_by": "id", "target": "x", "parts": ["Y"]}]
        with mock.patch.object(daemon_mod.subprocess, "run") as run:
            for b in bad:
                reply = json.loads(exchange(self.d, dict(b, type="iterm")))
                self.assertFalse(reply["ok"], b)
        run.assert_not_called()

    def test_osascript_error_is_returned(self):
        self.deliver("allow")
        fail = subprocess.CompletedProcess([], 1, stdout="", stderr="-1743 not authorized")
        with mock.patch.object(daemon_mod.subprocess, "run", return_value=fail):
            reply = json.loads(exchange(self.d, {"type": "iterm", "session_id": "s1",
                                                 "match_by": "tty",
                                                 "target": "/dev/ttys001", "parts": ["R"]}))
        self.assertEqual(reply, {"ok": False, "error": "-1743 not authorized"})


class TestPruneStale(unittest.TestCase):
    """prune_stale: old per-session leftovers go; live or recent ones stay."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(dir=HOME)
        os.mkdir(os.path.join(self.dir, "cooldowns"))
        self.now = time.time()

    def make(self, name, content="", age_days=3):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(content)
        t = self.now - age_days * 86400
        os.utime(path, (t, t))
        return path

    def test_prunes_old_dead_and_keeps_live_recent_and_unknown(self):
        gone = [self.make("session-a.lock", "999999"),          # dead pid
                self.make("session-b.lock", "garbage"),         # unreadable pid
                self.make("opencode-turn-ses_x", "\n"),
                self.make("opencode-answered-ses_y", "\n"),
                self.make("opc-reply-999999.sock"),
                self.make("cooldowns/abc-Bash", "1")]
        kept = [self.make("session-live.lock", str(os.getpid())),  # live watcher
                self.make(f"opc-reply-{os.getpid()}.sock"),        # live plugin
                self.make("session-new.lock", "999999", age_days=0.5),
                self.make("opencode-turn-ses_new", "\n", age_days=0.5),
                self.make("hookline.log", "x"),
                self.make("config", "x")]
        n = daemon_mod.prune_stale(self.dir, now=self.now)
        self.assertEqual(n, len(gone))
        for p in gone:
            self.assertFalse(os.path.exists(p), p)
        for p in kept:
            self.assertTrue(os.path.exists(p), p)

    def test_missing_dir_is_a_noop(self):
        self.assertEqual(daemon_mod.prune_stale(os.path.join(self.dir, "nope")), 0)


class TestResponseRouting(unittest.TestCase):
    def setUp(self):
        self.d = daemon_mod.Daemon()

    def register(self, tmux_pane="", response_file=""):
        self.d.sessions["s1"] = {"tmux_pane": tmux_pane, "tmux_socket": "/tmp/t.sock",
                                 "response_file": response_file}
        self.d.pending["r1"] = "s1"

    def test_allow_via_tmux_sends_1_enter(self):
        self.register(tmux_pane="%1")
        with mock.patch.object(daemon_mod, "TMUX_BIN", "/usr/bin/tmux"), \
             mock.patch.object(daemon_mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.d.handle_response("r1", "allow")
        run.assert_called_once_with(
            ["/usr/bin/tmux", "-S", "/tmp/t.sock", "send-keys", "-t", "%1", "1", "Enter"],
            capture_output=True,
        )
        self.assertNotIn("r1", self.d.pending)

    def test_deny_via_tmux_sends_escape(self):
        self.register(tmux_pane="%1")
        with mock.patch.object(daemon_mod, "TMUX_BIN", "/usr/bin/tmux"), \
             mock.patch.object(daemon_mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.d.handle_response("r1", "deny")
        keys = run.call_args[0][0]
        self.assertIn("Escape", keys)
        self.assertNotIn("Enter", keys)

    def test_allow_without_tmux_writes_response_file(self):
        rf = os.path.join(HOME, "resp-allow")
        self.register(response_file=rf)
        with mock.patch.object(daemon_mod.subprocess, "run") as run:
            self.d.handle_response("r1", "allow")
        run.assert_not_called()
        with open(rf) as f:
            self.assertEqual(f.read(), "allow")
        self.assertEqual(os.stat(rf).st_mode & 0o777, 0o600)
        self.assertNotIn("r1", self.d.pending)

    def test_retry_writes_retry_and_clears_pending(self):
        rf = os.path.join(HOME, "resp-retry")
        self.register(response_file=rf)
        self.d.handle_response("r1", "retry")
        with open(rf) as f:
            self.assertEqual(f.read(), "retry")
        self.assertNotIn("r1", self.d.pending)

    def test_answer_writes_answer_label_and_clears_pending(self):
        rf = os.path.join(HOME, "resp-answer")
        self.register(response_file=rf)
        with mock.patch.object(daemon_mod.subprocess, "run") as run:
            self.d.handle_response("r1", "answer|Alpha")
        run.assert_not_called()  # questions route via response file, never tmux
        with open(rf) as f:
            self.assertEqual(f.read(), "answer|Alpha")
        self.assertEqual(os.stat(rf).st_mode & 0o777, 0o600)
        self.assertNotIn("r1", self.d.pending)

    def test_answer_via_tmux_sends_option_number(self):
        self.register(tmux_pane="%1")
        self.d.question_options["r1"] = ["Alpha", "Beta", "Gamma"]
        with mock.patch.object(daemon_mod, "TMUX_BIN", "/usr/bin/tmux"), \
             mock.patch.object(daemon_mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.d.handle_response("r1", "answer|Beta")
        run.assert_called_once_with(
            ["/usr/bin/tmux", "-S", "/tmp/t.sock", "send-keys", "-t", "%1", "2", "Enter"],
            capture_output=True,
        )
        self.assertNotIn("r1", self.d.pending)
        self.assertNotIn("r1", self.d.question_options)

    def test_unknown_req_id_is_ignored(self):
        with mock.patch.object(daemon_mod.subprocess, "run") as run:
            self.d.handle_response("nope", "allow")
        run.assert_not_called()
        self.assertEqual(self.d.pending, {})


class TestSendNtfyActions(unittest.TestCase):
    """ntfy payload buttons: default trio, or adapter-provided question options."""

    def send(self, actions=None):
        d = daemon_mod.Daemon()
        captured = {}

        def fake_urlopen(req, timeout=10):
            captured["payload"] = json.loads(req.data)

            class R:
                def read(self):
                    return json.dumps({"id": "nid"}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return R()

        with mock.patch.object(d, "_throttle"), \
             mock.patch.object(daemon_mod.urllib.request, "urlopen", fake_urlopen):
            ok = d.send_ntfy({"HOOKLINE_TOPIC": "tp"}, "t", "m", "req1", actions)
        self.assertTrue(ok)
        return captured["payload"]

    def test_default_trio_when_actions_omitted(self):
        acts = self.send()["actions"]
        self.assertEqual([a["label"] for a in acts], ["Allow", "Deny", "Retry"])
        self.assertEqual(acts[0]["body"], "allow|req1")

    def test_custom_actions_carry_payload_and_req_id(self):
        acts = self.send([{"label": "Alpha", "payload": "answer|Alpha"}])["actions"]
        self.assertEqual(len(acts), 1)
        self.assertEqual(acts[0]["label"], "Alpha")
        self.assertEqual(acts[0]["body"], "answer|Alpha|req1")
        self.assertEqual(acts[0]["method"], "POST")

    def test_empty_actions_means_no_buttons(self):
        acts = self.send([])["actions"]
        self.assertEqual(acts, [])


class TestHeartbeat(unittest.TestCase):
    def test_touch_and_age_roundtrip(self):
        path = os.path.join(HOME, "hb-test")
        self.assertEqual(daemon_mod.age(path), -1)
        daemon_mod.touch(path)
        self.assertGreaterEqual(daemon_mod.age(path), 0)
        self.assertFalse(daemon_mod.age(path) < 0)

    def test_serve_loop_touches_heartbeat_and_answers_status(self):
        d = daemon_mod.Daemon()
        thread = threading.Thread(target=d.serve, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not os.path.exists(daemon_mod.SOCKET_PATH):
                time.sleep(0.1)
            self.assertTrue(os.path.exists(daemon_mod.SOCKET_PATH), "socket never bound")

            client = socket.socket(socket.AF_UNIX)
            client.settimeout(3)
            client.connect(daemon_mod.SOCKET_PATH)
            client.sendall(json.dumps({"type": "status"}).encode())
            client.shutdown(socket.SHUT_WR)
            reply = json.loads(client.recv(4096).decode())
            client.close()
            self.assertEqual(reply["pid"], os.getpid())
            self.assertGreaterEqual(reply["heartbeat_age"], 0)

            first = os.path.getmtime(daemon_mod.HEARTBEAT_PATH)
            time.sleep(1.5)
            second = os.path.getmtime(daemon_mod.HEARTBEAT_PATH)
            self.assertGreater(second, first, "serve loop stopped touching heartbeat")
        finally:
            d._stop.set()
            thread.join(timeout=5)

    def test_start_touches_both_heartbeats_before_threads(self):
        d = daemon_mod.Daemon()
        # start() blocks in serve(); exercise just its prologue via serve-fake.
        with mock.patch.object(daemon_mod.Daemon, "serve"), \
             mock.patch.object(daemon_mod, "threading") as fake_threads:
            d.start()
        self.assertGreaterEqual(daemon_mod.age(daemon_mod.HEARTBEAT_PATH), 0)
        self.assertGreaterEqual(daemon_mod.age(daemon_mod.SSE_HEARTBEAT_PATH), 0)
        # two SSE listeners: response topic (buttons) + bare topic (typed replies)
        calls = fake_threads.Thread.call_args_list
        self.assertEqual(len(calls), 2, calls)
        self.assertEqual(calls[0].kwargs["args"], ("-response",))
        self.assertEqual(calls[1].kwargs["args"], ("",))


class FakeSseResponse:
    """Minimal stand-in for an SSE stream: connects, immediately ends."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter([])


def drive_sse(d, script, stop_after):
    """Run sse_listener with a scripted urlopen; returns (info, warning) lists.

    script[n] is returned by the nth urlopen call (or raised when it is an
    exception); the stop_after-th call sets d._stop so the loop exits.
    """
    info, warning = [], []
    calls = {"n": 0}

    def fake_urlopen(*args, **kwargs):
        n = calls["n"]
        calls["n"] += 1
        if n >= stop_after:
            d._stop.set()
        action = script[min(n, len(script) - 1)]
        if isinstance(action, BaseException):
            raise action
        return action

    with mock.patch.object(d.log, "info", side_effect=lambda m, *a, **k: info.append(m)), \
         mock.patch.object(d.log, "warning", side_effect=lambda m, *a, **k: warning.append(m)), \
         mock.patch.object(daemon_mod.time, "sleep"), \
         mock.patch.object(daemon_mod.urllib.request, "urlopen", fake_urlopen):
        d.sse_listener()
    return info, warning


class TestSseLogging(unittest.TestCase):
    """The daemon log records SSE state changes, not routine reconnects."""

    def test_idle_timeout_reconnects_silently(self):
        d = daemon_mod.Daemon()
        info, warning = drive_sse(d, [socket.timeout("timed out")], stop_after=3)
        self.assertEqual(info, [])
        self.assertEqual(warning, [])

    def test_clean_close_announces_connect_exactly_once(self):
        d = daemon_mod.Daemon()
        info, warning = drive_sse(d, [FakeSseResponse()], stop_after=3)
        connected = [m for m in info if "SSE connected" in m]
        self.assertEqual(len(connected), 1, info)
        self.assertEqual(warning, [])

    def test_error_streak_logs_one_warning_then_recovery(self):
        d = daemon_mod.Daemon()
        info, warning = drive_sse(
            d,
            [daemon_mod.urllib.error.URLError("down"), FakeSseResponse()],
            stop_after=4,
        )
        lost = [m for m in warning if "SSE lost" in m]
        self.assertEqual(len(lost), 1, warning)
        connected = [m for m in info if "SSE connected" in m]
        self.assertEqual(len(connected), 1, info)


class TestSseAnswerRouting(unittest.TestCase):
    """The response-topic body format answer|<label>|<req_id> parses back to
    decision='answer|<label>' with a clean req_id — rsplit from the right."""

    def test_answer_body_routes_with_label(self):
        d = daemon_mod.Daemon()
        handled = []

        class LineSse(FakeSseResponse):
            def __iter__(self):
                return iter([json.dumps(
                    {"message": "answer|Alpha|r1"}).encode()])

        class SyncThread:
            def __init__(self, target=None, args=(), daemon=False, **kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with mock.patch.object(d, "handle_response",
                               side_effect=lambda r, dec: handled.append((r, dec))), \
             mock.patch.object(daemon_mod.threading, "Thread", SyncThread):
            drive_sse(d, [LineSse()], stop_after=1)
        self.assertEqual(handled, [("r1", "answer|Alpha")])


class TestTypedReply(unittest.TestCase):
    """Bare replies from the ntfy app: option number/letter, retry/allow/deny
    words, invalid-reply feedback, and the multi-prompt picker flow."""

    def setUp(self):
        self.d = daemon_mod.Daemon()
        self.handled = []
        self.sent = []   # (title, message, req_id, actions) via send_ntfy
        self.sent_force = []
        patcher = mock.patch.object(
            self.d, "send_ntfy",
            side_effect=lambda cfg, t, m, r, actions=None, force=False: (
                self.sent.append((t, m, r, actions)),
                self.sent_force.append(force), True)[2],
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def arm(self, req="r1", session="s1",
            options=("One", "Two", "Three", "Four")):
        self.d.sessions[session] = {"response_file": "/tmp/r",
                                    "notify_title": "[label] question"}
        self.d.pending[req] = session
        self.d.question_options[req] = list(options)
        return mock.patch.object(
            self.d, "handle_response",
            side_effect=lambda r, dec: self.handled.append((r, dec)),
        )

    def test_numeric_reply_maps_to_label(self):
        with self.arm():
            self.d.handle_typed_reply("4")
        self.assertEqual(self.handled, [("r1", "answer|Four")])

    def test_letter_reply_case_insensitive(self):
        with self.arm():
            self.d.handle_typed_reply("d")
        self.assertEqual(self.handled, [("r1", "answer|Four")])

    def arm_done(self):
        with self.arm(options=("Continue",)) as m:
            self.d.free_text.add("r1")
        return m

    def test_done_go_word_maps_to_continue(self):
        with self.arm(options=("Continue",)):
            self.d.free_text.add("r1")
            self.d.handle_typed_reply("go")
        self.assertEqual(self.handled, [("r1", "answer|Continue")])

    def test_done_do_text_passes_through(self):
        with self.arm(options=("Continue",)):
            self.d.free_text.add("r1")
            self.d.handle_typed_reply("do fix the flaky test, then run lint")
        self.assertEqual(
            self.handled, [("r1", "answer|fix the flaky test, then run lint")])

    def test_done_garbage_gets_done_feedback(self):
        with self.arm(options=("Continue",)):
            self.d.free_text.add("r1")
            self.d.handle_typed_reply("two")
        self.assertEqual(self.handled, [])
        self.assertIn("go, or do <instruction>", self.sent[0][1])

    def test_reply_with_nothing_pending_gets_notice(self):
        # used to be dropped silently ("no pending prompt, ignoring")
        self.d.handle_typed_reply("do the rest")
        self.assertEqual(len(self.sent), 1)
        title, body, _, actions = self.sent[0]
        self.assertIn("not delivered", title)
        self.assertIn("'do the rest'", body)
        self.assertIn("nothing is waiting", body)
        self.assertEqual(actions, [])
        self.assertTrue(self.sent_force[0])

    def test_notice_names_recent_reply_target(self):
        # typed right after tapping Continue: say where that tap went
        self.d.sessions["s1"] = {"notify_title": "[codex · resu-me] Done",
                                 "response_file": ""}
        self.d.pending["r1"] = "s1"
        self.d.question_options["r1"] = ["Continue"]
        with mock.patch.object(self.d, "_write_response"):
            self.d.handle_response("r1", "answer|Continue")
        self.d.handle_typed_reply("do the rest")
        body = self.sent[0][1]
        self.assertIn("[codex · resu-me] Done", body)
        self.assertIn("Continue", body)

    def test_do_text_ignored_without_done_prompt(self):
        with self.arm():
            self.d.handle_typed_reply("do something")
        self.assertEqual(self.handled, [])

    def test_typed_reply_re_allows_do_text(self):
        self.assertTrue(daemon_mod.TYPED_REPLY_RE.match("do fix it, now!"))
        self.assertFalse(daemon_mod.TYPED_REPLY_RE.match("not a do reply"))

    def test_reply_one_maps_to_first_label(self):
        with self.arm(options=("Alpha", "Beta", "Gamma")):
            self.d.handle_typed_reply("1")
        self.assertEqual(self.handled, [("r1", "answer|Alpha")])

    def test_out_of_range_gets_feedback_and_keeps_pending(self):
        with self.arm():
            for text in ("9", "0", "Z", "12", "hi", "", "1a"):
                self.d.handle_typed_reply(text)
        self.assertEqual(self.handled, [])
        self.assertIn("r1", self.d.pending)  # nothing consumed
        # empty string is not an attempt — every other miss pushes feedback
        self.assertEqual(len(self.sent), 6)
        title, msg, req, actions = self.sent[0]
        self.assertIn("invalid reply", title)
        self.assertIn("Reply 1-4 (or A-D)", msg)
        self.assertEqual(req, "r1")
        self.assertEqual([a["payload"] for a in actions], ["retry", "deny"])

    def test_word_guess_two_gets_feedback(self):
        with self.arm():
            self.d.handle_typed_reply("two")
        self.assertEqual(self.handled, [])
        self.assertEqual(len(self.sent), 1)   # feedback, not resolution
        self.assertIn("r1", self.d.pending)

    def test_invalid_reply_carries_alert_header(self):
        with self.arm():
            self.d.sessions["s1"]["alert_header"] = "proj · main · /work"
            self.d.handle_typed_reply("9")
        self.assertEqual(len(self.sent), 1)
        title, msg, req, actions = self.sent[0]
        self.assertTrue(msg.startswith("proj · main · /work\n\n"))
        self.assertIn("Reply 1-4 (or A-D)", msg)
        self.assertEqual(req, "r1")

    def test_word_guess_without_question_is_silent(self):
        self.d.sessions["s1"] = {"response_file": "/tmp/r"}
        self.d.pending["r1"] = "s1"
        self.d.handle_typed_reply("two")
        self.assertEqual(self.handled, [])
        self.assertEqual(self.sent, [])

    def test_retry_routes_to_single_pending(self):
        with self.arm():
            self.d.handle_typed_reply("retry")
        self.assertEqual(self.handled, [("r1", "retry")])

    def test_deny_routes_to_single_pending(self):
        with self.arm():
            self.d.handle_typed_reply("deny")
        self.assertEqual(self.handled, [("r1", "deny")])

    def test_allow_routes_to_permission_prompt(self):
        self.d.sessions["s1"] = {"response_file": "/tmp/r"}
        self.d.pending["r1"] = "s1"
        with mock.patch.object(
            self.d, "handle_response",
            side_effect=lambda r, dec: self.handled.append((r, dec)),
        ):
            self.d.handle_typed_reply("allow")
        self.assertEqual(self.handled, [("r1", "allow")])

    def test_allow_on_question_gets_feedback(self):
        with self.arm():
            self.d.handle_typed_reply("allow")
        self.assertEqual(self.handled, [])    # a question cannot be allowed
        self.assertEqual(len(self.sent), 1)
        self.assertIn("r1", self.d.pending)

    def test_word_reply_with_two_pending_asks_which_prompt(self):
        with self.arm():
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.handle_typed_reply("retry")
            self.d.handle_typed_reply("deny")
        self.assertEqual(self.handled, [])
        self.assertEqual(len(self.sent), 2)      # picker pushed per attempt
        title, msg, req, actions = self.sent[-1]
        self.assertEqual(title, "hookline — which prompt?")
        self.assertIn("1. [label] question (question)", msg)
        self.assertIn("2. hookline (permission)", msg)
        self.assertIn("your 'deny' applies to it", msg)
        self.assertEqual(req, "r2")
        self.assertIn("r1", self.d.pending)      # nothing resolved
        self.assertIn("r2", self.d.pending)

    def test_two_questions_pending_number_queues_and_asks(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.question_options["r2"] = ["Yes", "No"]
            self.d.handle_typed_reply("4")
        self.assertEqual(self.handled, [])
        self.assertEqual(len(self.sent), 1)
        title, msg, req, actions = self.sent[0]
        self.assertEqual(title, "hookline — which prompt?")
        self.assertIn("Reply 1-2 to pick the prompt", msg)
        self.assertIn("your '4' applies to it", msg)

    def test_pick_then_option_resolves_the_chosen_question(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.question_options["r2"] = ["Yes", "No"]
            self.d.handle_typed_reply("1")           # pick prompt 1
            self.d.handle_typed_reply("4")           # option for it
        self.assertEqual(self.handled, [("r1", "answer|Four")])
        title, msg, req, actions = self.sent[-1]
        self.assertEqual(title, "hookline — prompt picked")
        self.assertIn("1. [label] question", msg)

    def test_queued_word_applies_to_picked_prompt(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.handle_typed_reply("deny")        # parked, picker shown
            self.d.handle_typed_reply("2")           # pick prompt 2 → applies
        self.assertEqual(self.handled, [("r2", "deny")])
        self.assertEqual(len(self.sent), 1)          # only the picker
        self.assertIn("r1", self.d.pending)

    def test_pick_routes_word_to_chosen_prompt(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.handle_typed_reply("2")           # pick prompt 2
            self.d.handle_typed_reply("retry")
        self.assertEqual(self.handled, [("r2", "retry")])
        self.assertEqual(self.d.pending, {"r1": "s1", "r2": "s2"})

    def test_allow_on_picked_question_gets_invalid_reply(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.handle_typed_reply("1")           # pick the question
            self.d.handle_typed_reply("allow")       # not a question answer
        self.assertEqual(self.handled, [])
        title, msg, req, actions = self.sent[-1]
        self.assertIn("invalid reply", title)
        self.assertEqual(req, "r1")
        self.assertEqual([a["payload"] for a in actions], ["retry", "deny"])

    def test_stale_pick_is_cleared_before_resolving(self):
        p1 = self.arm()
        with p1:
            self.d.sessions["s2"] = {"response_file": "/tmp/r2"}
            self.d.pending["r2"] = "s2"
            self.d.handle_typed_reply("1")           # pick prompt 1
            self.d.pick_ts -= 600                    # age it past PICK_TTL
            self.d.handle_typed_reply("2")           # fresh: picks r2
        self.assertEqual(self.handled, [])           # (a live pick would
        title, msg, req, actions = self.sent[-1]     #  answer r1 with "Two")
        self.assertEqual(title, "hookline — prompt picked")
        self.assertIn("2. hookline (permission)", msg)

    def test_permission_prompt_ignored(self):
        # no options stored (permission notify) → nothing to resolve against
        self.d.sessions["s1"] = {"response_file": "/tmp/r"}
        self.d.pending["r1"] = "s1"
        self.d.handle_typed_reply("1")
        self.assertEqual(self.handled, [])
        self.assertEqual(self.sent, [])       # not a question — stay silent

    def test_resolution_clears_pending_and_options(self):
        self.d.sessions["s1"] = {"response_file": "/tmp/r"}
        self.d.pending["r1"] = "s1"
        self.d.question_options["r1"] = ["One", "Two"]
        with mock.patch.object(self.d, "_write_response") as wr:
            self.d.handle_typed_reply("2")
        wr.assert_called_once_with("/tmp/r", "answer|Two")
        self.assertEqual(self.d.pending, {})
        self.assertEqual(self.d.question_options, {})

    def test_sse_bare_body_dispatches_typed_reply(self):
        seen = []
        self._drive_sse_bodies(["D", "retry", "two", "12"], seen)
        self.assertEqual(seen, ["D", "retry", "two", "12"])

    def test_sse_ignores_notification_echo_bodies(self):
        seen = []
        self._drive_sse_bodies(
            ["[label] question — Pick one\n1. Alpha: a",
             "No response after 900s — agent waiting",
             "{}"],
            seen,
        )
        self.assertEqual(seen, [])

    def _drive_sse_bodies(self, bodies, seen):
        class LineSse(FakeSseResponse):
            def __iter__(self_inner):
                return iter([json.dumps({"message": b}).encode() for b in bodies])

        class SyncThread:
            def __init__(self, target=None, args=(), daemon=False, **kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        with mock.patch.object(self.d, "handle_typed_reply",
                               side_effect=lambda t: seen.append(t)), \
             mock.patch.object(daemon_mod.threading, "Thread", SyncThread):
            drive_sse(self.d, [LineSse()], stop_after=1)


class TestLogRotation(unittest.TestCase):
    def test_log_file_is_capped_with_one_backup(self):
        d = daemon_mod.Daemon()
        self.assertEqual(len(d.log.handlers), 1)
        handler = d.log.handlers[0]
        self.assertIsInstance(handler, logging.handlers.RotatingFileHandler)
        self.assertEqual(handler.maxBytes, daemon_mod.LOG_MAX_BYTES)
        # ~10KB records: ~960KB total must roll over into daemon.log.1
        for _ in range(96):
            d.log.info("rotation-probe " + "x" * 10240)
        handler.flush()
        active = os.path.getsize(daemon_mod.LOG_PATH)
        backup = daemon_mod.LOG_PATH + ".1"
        self.assertLessEqual(active, daemon_mod.LOG_MAX_BYTES + 16 * 1024)
        self.assertTrue(os.path.exists(backup), "no rotated backup created")
        self.assertGreater(os.path.getsize(backup), 0)


class TestWatchdog(unittest.TestCase):
    def test_file_age_missing_is_none(self):
        self.assertIsNone(watchdog_mod.file_age(os.path.join(HOME, "nope")))

    def test_file_age_reads_mtime(self):
        path = os.path.join(HOME, "hb-age")
        with open(path, "w") as f:
            f.write("x")
        os.utime(path, (time.time() - 100, time.time() - 100))
        self.assertAlmostEqual(watchdog_mod.file_age(path), 100, delta=2)

    def test_is_stale_fresh_old_missing(self):
        path = os.path.join(HOME, "hb-stale")
        daemon_mod.touch(path)
        self.assertFalse(watchdog_mod.is_stale(path, 120))
        os.utime(path, (time.time() - 300, time.time() - 300))
        self.assertTrue(watchdog_mod.is_stale(path, 120))
        self.assertTrue(watchdog_mod.is_stale(os.path.join(HOME, "gone"), 120))

    def test_decide_matrix(self):
        d = watchdog_mod.decide
        self.assertEqual(d(False, False, True, True), "skip-not-installed")
        self.assertEqual(d(True, False, True, True), "skip-not-loaded")
        self.assertEqual(d(True, True, True, False), "restart")
        self.assertEqual(d(True, True, False, True), "restart")
        self.assertEqual(d(True, True, True, True), "restart")
        self.assertEqual(d(True, True, False, False), "ok")


class TestWatchdogInitSystem(unittest.TestCase):
    """Platform dispatch: HOOKLINE_INIT_SYSTEM override + launchd/systemd/none
    branches in the watchdog (decide() itself stays pure — covered above)."""

    def test_override_wins_for_every_value(self):
        for name in ("launchd", "systemd", "none"):
            with mock.patch.dict(os.environ, {"HOOKLINE_INIT_SYSTEM": name}):
                self.assertEqual(watchdog_mod.init_system(), name)

    def test_unknown_override_falls_through_to_platform(self):
        with mock.patch.dict(os.environ, {"HOOKLINE_INIT_SYSTEM": "bogus"}):
            detected = watchdog_mod.init_system()
        self.assertIn(detected, ("launchd", "systemd", "none"))

    def test_daemon_job_installed_dispatches_by_platform(self):
        unit = os.path.join(HOME, ".config/systemd/user/hookline-daemon.service")
        os.makedirs(os.path.dirname(unit), exist_ok=True)
        with open(unit, "w"):
            pass
        with mock.patch.object(watchdog_mod, "init_system", return_value="systemd"):
            self.assertTrue(watchdog_mod.daemon_job_installed())
        with mock.patch.object(watchdog_mod, "init_system", return_value="launchd"):
            self.assertFalse(watchdog_mod.daemon_job_installed())
        os.remove(unit)
        with mock.patch.object(watchdog_mod, "init_system", return_value="systemd"):
            self.assertFalse(watchdog_mod.daemon_job_installed())

    def test_daemon_loaded_launchd_uses_launchctl(self):
        with mock.patch.object(watchdog_mod, "init_system", return_value="launchd"), \
             mock.patch.object(watchdog_mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(watchdog_mod.daemon_loaded())
        run.assert_called_once_with(
            ["launchctl", "list", "com.hookline.daemon"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def test_daemon_loaded_systemd_uses_is_enabled(self):
        with mock.patch.object(watchdog_mod, "init_system", return_value="systemd"), \
             mock.patch.object(watchdog_mod, "_systemctl", return_value="/usr/bin/systemctl"), \
             mock.patch.object(watchdog_mod.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(watchdog_mod.daemon_loaded())
        run.assert_called_once_with(
            ["/usr/bin/systemctl", "--user", "is-enabled", "--quiet",
             "hookline-daemon.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def test_daemon_loaded_none_skips_subprocess(self):
        with mock.patch.object(watchdog_mod, "init_system", return_value="none"), \
             mock.patch.object(watchdog_mod.subprocess, "run") as run:
            self.assertFalse(watchdog_mod.daemon_loaded())
        run.assert_not_called()

    def test_restart_daemon_systemd_issues_restart(self):
        with mock.patch.object(watchdog_mod, "init_system", return_value="systemd"), \
             mock.patch.object(watchdog_mod, "_systemctl", return_value="/usr/bin/systemctl"), \
             mock.patch.object(watchdog_mod.subprocess, "run") as run:
            watchdog_mod.restart_daemon()
        run.assert_called_once_with(
            ["/usr/bin/systemctl", "--user", "restart", "hookline-daemon.service"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )

    def test_restart_daemon_none_is_noop(self):
        with mock.patch.object(watchdog_mod, "init_system", return_value="none"), \
             mock.patch.object(watchdog_mod.subprocess, "run") as run:
            watchdog_mod.restart_daemon()
        run.assert_not_called()


class TestSnoozeSend(unittest.TestCase):
    """send_ntfy honours the mute window; force bypasses it (confirmations)."""

    def setUp(self):
        self.d = daemon_mod.Daemon()
        daemon_mod.clear_snooze()
        self.addCleanup(daemon_mod.clear_snooze)

    def test_snoozed_window_skips_send(self):
        daemon_mod.set_snooze(60)
        with mock.patch.object(self.d, "_throttle") as th, \
             mock.patch.object(daemon_mod.urllib.request, "urlopen") as up:
            ok = self.d.send_ntfy({"HOOKLINE_TOPIC": "tp"}, "t", "m", "req1")
        self.assertFalse(ok)
        up.assert_not_called()     # no network attempt at all
        th.assert_not_called()     # returns before the throttle sleep

    def test_expired_window_still_sends(self):
        with open(daemon_mod.SNOOZE_PATH, "w") as f:
            f.write(str(int(time.time()) - 1))
        called = {}

        def fake(req, timeout=10):
            called["y"] = True
            raise OSError("no network")

        with mock.patch.object(self.d, "_throttle"), \
             mock.patch.object(daemon_mod.urllib.request, "urlopen", fake):
            self.d.send_ntfy({"HOOKLINE_TOPIC": "tp"}, "t", "m", "req1")
        self.assertTrue(called.get("y"))   # attempted, not skipped

    def test_force_bypasses_snooze(self):
        daemon_mod.set_snooze(60)
        called = {}

        def fake(req, timeout=10):
            called["y"] = True

            class R:
                def read(self):
                    return json.dumps({"id": "nid"}).encode()

                def __enter__(self):
                    return self

                def __exit__(self, *exc):
                    return False

            return R()

        with mock.patch.object(self.d, "_throttle"), \
             mock.patch.object(daemon_mod.urllib.request, "urlopen", fake):
            ok = self.d.send_ntfy({"HOOKLINE_TOPIC": "tp"}, "t", "m", "",
                                  force=True)
        self.assertTrue(ok)
        self.assertTrue(called.get("y"))


class TestSnoozeReplies(unittest.TestCase):
    """Typed 'snooze [minutes]' / 'unsnooze' and the response-topic button:
    flip the mute window, never resolve a pending prompt, always confirm."""

    def setUp(self):
        self.d = daemon_mod.Daemon()
        daemon_mod.clear_snooze()
        self.addCleanup(daemon_mod.clear_snooze)
        self.sent = []
        self.sent_force = []
        p = mock.patch.object(
            self.d, "send_ntfy",
            side_effect=lambda cfg, t, m, r, actions=None, force=False: (
                self.sent.append((t, m, r, actions)),
                self.sent_force.append(force), True)[2],
        )
        p.start()
        self.addCleanup(p.stop)
        self.d.sessions["s1"] = {"response_file": "/tmp/r"}
        self.d.pending["r1"] = "s1"
        self.d.question_options["r1"] = ["One", "Two"]

    def read_exp(self):
        with open(daemon_mod.SNOOZE_PATH) as f:
            return int(f.read())

    def test_snooze_defaults_to_60m_and_keeps_pending(self):
        self.d.handle_typed_reply("snooze")
        self.assertTrue(daemon_mod.snooze_active())
        self.assertAlmostEqual(self.read_exp(), time.time() + 3600, delta=10)
        self.assertIn("r1", self.d.pending)          # prompt untouched
        self.assertEqual(self.d.question_options["r1"], ["One", "Two"])
        title, msg, req, actions = self.sent[0]
        self.assertIn("60m", msg)
        self.assertIn("until", msg)
        self.assertEqual(actions[0]["payload"], "unsnooze")
        self.assertTrue(self.sent_force[0])

    def test_snooze_parses_minutes(self):
        self.d.handle_typed_reply("snooze 15")
        self.assertTrue(daemon_mod.snooze_active())
        self.assertAlmostEqual(self.read_exp(), time.time() + 900, delta=10)

    def test_snooze_invalid_minutes_feedback_only(self):
        for bad in ("snooze 0", "snooze 10081", "snooze 99999"):
            self.d.handle_typed_reply(bad)
            self.assertFalse(daemon_mod.snooze_active())
        self.assertIn("1-10080", self.sent[0][1])
        self.assertTrue(all(self.sent_force))
        self.assertIn("r1", self.d.pending)

    def test_unsnooze_reply_clears_and_confirms(self):
        daemon_mod.set_snooze(60)
        self.d.handle_typed_reply("unsnooze")
        self.assertFalse(daemon_mod.snooze_active())
        self.assertEqual(self.sent[0][1], "Notifications resumed")
        self.assertTrue(self.sent_force[0])

    def test_unsnooze_button_from_response_topic(self):
        daemon_mod.set_snooze(60)
        self.d.handle_response("", "unsnooze")
        self.assertFalse(daemon_mod.snooze_active())
        self.assertEqual(self.sent[0][1], "Notifications resumed")
        self.assertIn("r1", self.d.pending)   # never resolves a prompt

    def test_confirmation_not_blocked_by_active_window(self):
        daemon_mod.set_snooze(60)             # window already open
        self.d.handle_typed_reply("snooze")   # extend → confirm must go out
        self.assertTrue(self.sent_force[0])
        self.assertIn("60m", self.sent[0][1])

    def test_typed_reply_re_snooze_forms(self):
        self.assertTrue(daemon_mod.TYPED_REPLY_RE.match("snooze"))
        self.assertTrue(daemon_mod.TYPED_REPLY_RE.match("snooze 15"))
        self.assertTrue(daemon_mod.TYPED_REPLY_RE.match("unsnooze"))
        self.assertFalse(daemon_mod.TYPED_REPLY_RE.match("snooze 15 x"))
        self.assertFalse(daemon_mod.TYPED_REPLY_RE.match("snoozed hard"))
        self.assertFalse(daemon_mod.TYPED_REPLY_RE.match("Notifications resumed"))


class TestContextKeyword(unittest.TestCase):
    """Typed 'context' while a prompt pends: a side notification carries an
    assessed ≤10-line transcript summary; the prompt itself stays pending."""

    def setUp(self):
        self.d = daemon_mod.Daemon()
        self.sent = []   # (title, message, req_id, actions, force)
        p = mock.patch.object(
            self.d, "send_ntfy",
            side_effect=lambda cfg, t, m, r, actions=None, force=False: (
                self.sent.append((t, m, r, actions, force)), True)[1],
        )
        p.start()
        self.addCleanup(p.stop)
        self.tf = os.path.join(HOME, "ctx-transcript.jsonl")
        with open(self.tf, "w") as f:
            for i in range(30):
                f.write('{"type":"user","n":%d}\n' % i)
        self.d.sessions["s1"] = {
            "notify_title": "[proj] Bash",
            "provider": "claude",
            "transcript_path": self.tf,
            "cwd": HOME,
            "alert_header": "proj · main · /work",
        }
        self.d.pending["r1"] = "s1"
        self.d.question_options["r1"] = ["One", "Two"]

    def test_context_matches_typed_reply_regex(self):
        self.assertTrue(daemon_mod.TYPED_REPLY_RE.match("context"))

    def test_summary_notify_keeps_prompt_pending(self):
        summary12 = "\n".join(f"line {i}" for i in range(1, 13))
        with mock.patch.object(daemon_mod, "headless_summary",
                               return_value=summary12) as hs:
            self.d.handle_typed_reply("context")
        hs.assert_called_once()
        self.assertEqual(hs.call_args[0][0], "claude")     # provider first
        self.assertEqual(len(self.sent), 1)
        title, msg, req, actions, force = self.sent[0]
        self.assertEqual(title, "[proj] Bash — context")
        self.assertEqual(len(msg.splitlines()), 12)         # 2 header + 10
        self.assertTrue(msg.startswith("proj · main · /work\n\n"))
        self.assertEqual(req, "r1")
        self.assertEqual(actions, [])                       # no buttons
        self.assertTrue(force)                              # bypasses snooze
        # original prompt untouched — still answerable afterwards
        self.assertEqual(self.d.pending, {"r1": "s1"})
        self.assertEqual(self.d.question_options["r1"], ["One", "Two"])

    def test_model_failure_falls_back_to_raw_tail_last_lines(self):
        with mock.patch.object(daemon_mod, "headless_summary",
                               return_value=None):
            self.d.handle_typed_reply("context")
        lines = self.sent[0][1].splitlines()
        self.assertEqual(len(lines), 12)          # 2 header + 10 tail lines
        self.assertEqual(lines[-1], '{"type":"user","n":29}')  # newest line
        self.assertIn("r1", self.d.pending)

    def test_no_transcript_notices_without_model_call(self):
        self.d.sessions["s1"]["transcript_path"] = "/nonexistent/x"
        with mock.patch.object(daemon_mod, "headless_summary") as hs:
            self.d.handle_typed_reply("context")
        hs.assert_not_called()
        self.assertIn("No transcript", self.sent[0][1])
        self.assertTrue(self.sent[0][4])
        self.assertIn("r1", self.d.pending)

    def test_opencode_session_reads_export(self):
        self.d.sessions["s1"].update(provider="opencode", transcript_path="")
        with mock.patch.object(daemon_mod, "opencode_export_tail",
                               return_value="user: hi\nassistant: working") as ex, \
             mock.patch.object(daemon_mod, "headless_summary",
                               return_value="one\ntwo") as hs:
            self.d.handle_typed_reply("context")
        ex.assert_called_once_with("s1")
        self.assertEqual(hs.call_args[0][0], "opencode")
        self.assertTrue(self.sent[0][1].endswith("one\ntwo"))
        self.assertTrue(self.sent[0][1].startswith("proj · main · /work\n\n"))
        self.assertIn("r1", self.d.pending)

    def test_no_pending_prompt_notifies_nothing_to_summarize(self):
        self.d.pending.clear()
        self.d.handle_typed_reply("context")
        self.assertIn("No pending prompt", self.sent[0][1])
        self.assertTrue(self.sent[0][4])
        self.assertEqual(self.d.pending, {})

    def test_register_stores_context_fields(self):
        reply = exchange(self.d, {
            "type": "register", "session_id": "s9",
            "provider": "codex", "transcript_path": "/tmp/t.jsonl",
            "cwd": "/work", "alert_header": "proj · main · /work",
        })
        self.assertEqual(reply, b"ok")
        self.assertEqual(self.d.sessions["s9"]["provider"], "codex")
        self.assertEqual(self.d.sessions["s9"]["transcript_path"],
                         "/tmp/t.jsonl")
        self.assertEqual(self.d.sessions["s9"]["cwd"], "/work")
        self.assertEqual(self.d.sessions["s9"]["alert_header"],
                         "proj · main · /work")

    def test_headless_summary_sets_guard_env_and_timeout(self):
        seen = {}

        def fake_run(cmd, **kw):
            seen["cmd"] = cmd
            seen.update(kw)

            class R:
                returncode = 0
                stdout = "ok\n"
            return R()

        with mock.patch.object(daemon_mod, "_find_bin",
                               return_value="/bin/x"), \
             mock.patch.object(daemon_mod.subprocess, "run", fake_run):
            out = daemon_mod.headless_summary("claude", "tail", HOME, 7)
        self.assertEqual(out, "ok\n")
        self.assertEqual(seen["cmd"][:2], ["/bin/x", "-p"])
        self.assertEqual(seen["env"]["HOOKLINE_CONTEXT_CHILD"], "1")
        self.assertEqual(seen["timeout"], 7)
        self.assertEqual(seen["cwd"], HOME)

    def test_headless_summary_timeout_returns_none(self):
        def fake_run(cmd, **kw):
            raise daemon_mod.subprocess.TimeoutExpired(cmd, 1)

        with mock.patch.object(daemon_mod, "_find_bin",
                               return_value="/bin/x"), \
             mock.patch.object(daemon_mod.subprocess, "run", fake_run):
            self.assertIsNone(
                daemon_mod.headless_summary("claude", "tail", HOME, 7))

    def test_headless_summary_unknown_provider_skips_binary_lookup(self):
        with mock.patch.object(daemon_mod, "_find_bin") as fb:
            self.assertIsNone(
                daemon_mod.headless_summary("mystery", "tail", HOME, 7))
            fb.assert_not_called()

    def test_fit_context_strips_ansi_and_caps(self):
        text = "\x1b[32m" + "\n".join(f"l{i}" for i in range(15))
        lines = daemon_mod.fit_context(text).splitlines()
        self.assertEqual(len(lines), 10)
        self.assertNotIn("\x1b", lines[0])
        self.assertEqual(lines[0], "l0")

    def test_fit_context_last_keeps_newest(self):
        out = daemon_mod.fit_context("\n".join(str(i) for i in range(30)),
                                     keep="last")
        self.assertEqual(out.splitlines()[-1], "29")
        self.assertEqual(len(out.splitlines()), 10)


if __name__ == "__main__":
    unittest.main()
