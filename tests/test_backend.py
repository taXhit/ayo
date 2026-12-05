import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ayo import server, sessions
from ayo.approval import Approvals, send


class FakeProcess:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.addCleanup(self.temp.cleanup)
        self.enterContext(patch.object(Path, "home", return_value=self.root))
        self.enterContext(patch.object(sessions, "HOME", self.root))
        self.old_claude = sessions.CLAUDE
        self.old_codex = sessions.CODEX
        sessions.CLAUDE = self.root / "claude"
        sessions.CODEX = self.root / "codex"
        (sessions.CLAUDE / "sessions").mkdir(parents=True)
        (sessions.CLAUDE / "projects").mkdir(parents=True)
        sessions.CODEX.mkdir(parents=True)

    def tearDown(self):
        sessions.CLAUDE = self.old_claude
        sessions.CODEX = self.old_codex

    def add_registry(self, session_id, **values):
        data = {"sessionId": session_id, "pid": os.getpid(), "cwd": "/tmp/project"}
        data.update(values)
        (sessions.CLAUDE / "sessions" / f"{session_id}.json").write_text(json.dumps(data))

    def add_transcript(self, session_id, content=None):
        path = sessions.CLAUDE / "projects" / "project"
        path.mkdir(exist_ok=True)
        fixture = Path(__file__).parent / "fixtures" / "transcript.jsonl"
        content = content if content is not None else fixture.read_text()
        (path / f"{session_id}.jsonl").write_text(content)

    def test_registry_interactive_tmux(self):
        self.add_registry("a", name="CLI", entrypoint="cli", tmux="proj-1:@2.%7")
        with patch("ayo.sessions._alive", return_value=True):
            row = sessions.claude_rows()[0]
        self.assertEqual(row["transport"], "tmux")
        self.assertEqual(row["pane_id"], "%7")
        self.assertEqual(row["tmux_name"], "proj-1")

    def test_registry_vscode_panel(self):
        self.add_registry("a", entrypoint="claude-vscode")
        with patch("ayo.sessions._alive", return_value=True):
            self.assertEqual(sessions.claude_rows()[0]["transport"], "vscode-panel")

    def test_registry_dead_pid_excluded(self):
        self.add_registry("a", pid=99999999)
        with patch("ayo.sessions._alive", return_value=False):
            self.assertEqual(sessions.claude_rows(), [])

    def test_registry_background_without_name_skipped(self):
        self.add_registry("a", kind="bg")
        with patch("ayo.sessions._alive", return_value=True):
            self.assertEqual(sessions.claude_rows(), [])

    def test_transcript_tail_and_latest_fields(self):
        content = "broken line\n" + Path(__file__).parent.joinpath("fixtures/transcript.jsonl").read_text()
        self.add_transcript("sid", content)
        result = sessions.transcript("sid")
        self.assertEqual(result["title"], "new")
        self.assertEqual(result["cost"], 1.2)
        self.assertEqual(result["model"], "fixture-model")

    def test_statusline_snapshot_round_trip(self):
        server.ingest("claude", "StatusLine", {"session_id": "valid_1", "cost": {"total_cost_usd": 2.5}, "model": {"id": "m"}, "context_window": {"used_percentage": 40}})
        self.add_registry("valid_1")
        with patch("ayo.sessions._alive", return_value=True):
            row = sessions.claude_rows()[0]
        self.assertEqual(row["cost_usd"], 2.5)
        self.assertEqual(row["context_pct"], 40)

    def test_statusline_bad_id_rejected(self):
        server.ingest("claude", "StatusLine", {"session_id": "bad/id", "cost": {"total_cost_usd": 2}})
        self.assertFalse((Path.home() / ".local/share/ayo/statusline/bad_id.json").exists())

    def test_statusline_stale_ignored(self):
        path = self.root / "stale.json"
        path.write_text(json.dumps({"cost_usd": 4, "ts": time.time() - 8 * 86400}))
        with patch("ayo.sessions.HOME", self.root), patch("ayo.sessions._statusline_snapshot", return_value={}):
            self.assertEqual(sessions._statusline_snapshot("sid"), {})

    def make_codex_db(self):
        db = sessions.CODEX / "state_5.sqlite"
        connection = sqlite3.connect(db)
        connection.execute("create table threads(id,title,name,cwd,model,tokens_used,first_user_message,archived,updated_at_ms,source)")
        now = int(time.time() * 1000)
        rows = [
            ("one", "Title", "", "/tmp", "unknown", 1, "", 0, now, "vscode"),
            ("sub", "Sub", "", "/tmp", "m", 1, "", 0, now, "subagent"),
            ("fallback", "", "", "/tmp", "unknown", 1, "Prompt title", 0, now, "vscode"),
            ("old", "Old", "", "/tmp", "unknown", 1, "", 1, now - 86400000, "vscode"),
        ]
        connection.executemany("insert into threads values(?,?,?,?,?,?,?,?,?,?)", rows)
        connection.commit()
        connection.close()

    def test_codex_mapping_and_filters(self):
        self.make_codex_db()
        rows = sessions.codex_rows()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["cost_note"], "unknown model")
        self.assertEqual(rows[1]["title"], "Prompt title")

    def test_pending_metadata_and_notification_dedupe(self):
        approvals = Approvals()
        first = approvals.event("x", "PermissionRequest", {}, "tmux", "folder", "%7")
        second = approvals.event("x", "Notification", {}, "vscode-panel", "other", "%8")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(first["pane_id"], "%7")

    def test_pending_clear_events(self):
        for event, data in (("PermissionDenied", {}), ("UserPromptSubmit", {}), ("Stop", {}), ("SessionEnd", {})):
            approvals = Approvals()
            approvals.event("x", "PermissionRequest", {"tool_name": "Bash"})
            approvals.event("x", event, data)
            self.assertNotIn("x", approvals.pending)

    def test_post_tool_same_tool_clears(self):
        approvals = Approvals()
        approvals.event("x", "PermissionRequest", {"tool_name": "Bash"})
        approvals.event("x", "PostToolUse", {"tool_name": "Bash"})
        self.assertNotIn("x", approvals.pending)

    def test_post_tool_different_tool_keeps(self):
        approvals = Approvals()
        approvals.event("x", "PermissionRequest", {"tool_name": "Bash"})
        approvals.event("x", "PostToolUse", {"tool_name": "Read"})
        self.assertIn("x", approvals.pending)

    def test_pending_ttl(self):
        approvals = Approvals()
        approvals.event("x", "PermissionRequest", {})
        approvals.pending["x"]["created_at"] -= 601
        approvals.expire()
        self.assertNotIn("x", approvals.pending)

    def test_metadata_refresh(self):
        approvals = server.approvals
        approvals.pending.clear()
        approvals.event("claude:x", "PermissionRequest", {}, "none", "", None)
        record = {"id": "claude:x", "transport": "tmux", "folder": "f", "pane_id": "%9", "pending": approvals.pending["claude:x"]}
        with patch("ayo.server.discover", return_value=[record]):
            server.rows()
        self.assertEqual(approvals.pending["claude:x"]["pane_id"], "%9")

    def test_answer_stale_id(self):
        self.assertEqual(Approvals().answer("x", "bad", "approve")["error"], "stale_request")

    def test_tmux_dry_run(self):
        self.assertEqual(send({"transport": "tmux", "pane_id": "%2"}, "approve", True)["command"][-1], "Enter")
        self.assertEqual(send({"transport": "tmux", "pane_id": "%2"}, "deny", True)["command"][-1], "Escape")

    def test_vscode_dry_run_focuses_checks_frontmost_then_keys(self):
        from ayo.approval import CODE_CLI, FRONTMOST_SCRIPT, FOCUS_KEYSTROKE
        request = {"transport": "vscode-panel", "folder": "proj", "cwd": "/ws/proj"}
        with patch("ayo.approval.vscode_workspace_for", return_value="/ws"):
            result = send(request, "deny", True)
        focus, frontmost, focus_prompt, inject = result["command"]
        self.assertEqual(focus, [CODE_CLI, "--reuse-window", "/ws"])
        self.assertEqual(frontmost[-1], FRONTMOST_SCRIPT)
        self.assertEqual(focus_prompt[-1], FOCUS_KEYSTROKE)
        self.assertEqual(inject[-1], 'tell application "System Events" to key code 53')

    def test_vscode_without_live_window_runs_nothing(self):
        calls = []
        request = {"transport": "vscode-panel", "folder": "proj", "cwd": "/nowhere"}
        with patch("ayo.approval.vscode_workspace_for", return_value=None):
            result = send(request, "approve", runner=lambda command: calls.append(command))
        self.assertEqual(result["error"], "no_window")
        self.assertEqual(calls, [])

    def test_vscode_refuses_key_when_not_frontmost(self):
        calls = []
        responses = iter([FakeProcess(stdout=""), FakeProcess(stdout="Finder")])

        def runner(command):
            calls.append(command)
            return next(responses)

        request = {"transport": "vscode-panel", "folder": "proj", "cwd": "/ws/proj"}
        with patch("ayo.approval.vscode_workspace_for", return_value="/ws"):
            result = send(request, "approve", runner=runner)
        self.assertEqual(result["error"], "no_window")
        self.assertEqual(len(calls), 2)
        self.assertNotIn("key code", str(calls))

    def test_accessibility_failure(self):
        notes = {}
        request = {"transport": "vscode-panel", "folder": "proj", "cwd": "/ws/proj", "session_id": "x"}
        responses = iter([
            FakeProcess(stdout=""),
            FakeProcess(stdout="Code\n"),
            FakeProcess(stdout=""),
            FakeProcess(returncode=1, stderr="assistive access"),
        ])
        with patch("ayo.approval.vscode_workspace_for", return_value="/ws"):
            result = send(request, "approve", notes=notes, runner=lambda command: next(responses))
        self.assertEqual(result["error"], "accessibility")
        self.assertIn("x", notes)

    def test_vscode_workspace_for_uses_live_lock_files(self):
        import tempfile
        from ayo import approval
        with tempfile.TemporaryDirectory() as lock_dir, tempfile.TemporaryDirectory() as workspace:
            workspace = os.path.realpath(workspace)
            (Path(lock_dir) / "1.lock").write_text(json.dumps({"pid": 111, "workspaceFolders": [workspace]}))
            (Path(lock_dir) / "2.lock").write_text(json.dumps({"pid": 222, "workspaceFolders": ["/elsewhere"]}))
            with patch.object(approval, "IDE_LOCK_DIR", Path(lock_dir)):
                with patch.object(approval, "pid_alive", side_effect=lambda pid: pid == 111):
                    inside = approval.vscode_workspace_for(os.path.join(workspace, "sub", "dir"))
                    other = approval.vscode_workspace_for("/elsewhere/x")
                    missing = approval.vscode_workspace_for("/not/open")
        self.assertEqual(inside, workspace)
        self.assertIsNone(other)
        self.assertIsNone(missing)

    def test_restore_after_failure(self):
        approvals = Approvals()
        request = approvals.event("x", "PermissionRequest", {}, "tmux", pane_id="%2")
        with patch("ayo.approval.send", return_value={"ok": False, "error": "failed", "message": "failed"}):
            result = approvals.answer("x", request["id"], "approve")
        self.assertFalse(result["ok"])
        self.assertIn("x", approvals.pending)

    def test_jump_dry_runs(self):
        with patch("ayo.server.subprocess.run", return_value=FakeProcess(stdout="")):
            result = server.jump({"transport": "tmux", "tmux_name": "proj"}, True)
        self.assertTrue(result["ok"])
        self.assertIn("=proj", str(result["commands"]))
        self.assertTrue(server.jump({"id": "app:claude"}, True)["ok"])
        self.assertTrue(server.jump({"transport": "none"}, True)["ok"])
        self.assertTrue(server.jump({"transport": "vscode-panel", "folder": "x"}, True)["ok"])

    def test_http_boundary(self):
        class TestServer(server.LocalHTTPServer):
            allow_reuse_address = True
        http_server = TestServer(("127.0.0.1", 0), server.Handler)
        thread = threading.Thread(target=http_server.serve_forever, daemon=True)
        thread.start()
        connection = HTTPConnection("127.0.0.1", http_server.server_port)
        connection.request("POST", "/api/hooks/event", "[1]", {"Content-Length": "3"})
        response = connection.getresponse()
        self.assertEqual(response.status, 400)
        connection.close()
        http_server.shutdown()
        http_server.server_close()

    def test_vscode_keybindings_heal_creates_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keybindings.json"
            with patch.object(server, "VSCODE_KEYBINDINGS", path):
                server.heal_vscode_keybindings()
                data = json.loads(path.read_text())
                self.assertIn(server.FOCUS_BINDING, data)
                mtime = path.stat().st_mtime
                server.heal_vscode_keybindings()
                self.assertEqual(path.stat().st_mtime, mtime)

    def test_jump_uses_absolute_tmux_path(self):
        from ayo.approval import TMUX
        self.assertTrue(TMUX.startswith("/"))
        with patch("ayo.server.subprocess.run", return_value=FakeProcess(stdout="")):
            no_clients = server.jump({"transport": "tmux", "tmux_name": "proj"}, True)
        self.assertIn(f"{TMUX} -CC attach -t =proj", no_clients["commands"][0][-1])
        with patch("ayo.server.subprocess.run", return_value=FakeProcess(stdout="/dev/ttys5\t1\n")):
            with_client = server.jump({"transport": "tmux", "tmux_name": "proj"}, True)
        self.assertEqual(with_client["commands"][0][:2], [TMUX, "switch-client"])
        bad = server.jump({"transport": "tmux", "tmux_name": "bad name;rm"}, True)
        self.assertFalse(bad["ok"])


if __name__ == "__main__":
    unittest.main()
