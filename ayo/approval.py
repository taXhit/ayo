import json
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

ACCESSIBILITY_MESSAGE = "Grant Accessibility to the app that runs AYO! (System Settings → Privacy & Security → Accessibility), then retry"
_ACCESSIBILITY_RE = re.compile(r"assistive access|not allowed|1002|-25211", re.IGNORECASE)

class Approvals:
    def __init__(self):
        self.pending = {}
        self.lock = threading.Lock()
        self.notes = {}
        self.notices = []

    def _detail(self, data):
        tool_input = data.get("tool_input") or {}
        tool_name = data.get("tool_name") or ""
        if isinstance(tool_input, dict):
            value = tool_input.get("command") or tool_input.get("description") or tool_input.get("file_path") or ""
            if tool_name and value:
                return f"{tool_name}: {value}"[:90]
        return str(data.get("message") or "needs your approval")[:90]

    def event(self, session_id, event, data, transport="none", folder="", pane_id=None, cwd=""):
        now = time.time()
        with self.lock:
            old = self.pending.get(session_id)
            if event == "Notification" and old and now - old["created_at"] <= 5:
                return old
            if event in ("PostToolUse", "PermissionDenied", "UserPromptSubmit", "Stop", "SessionEnd"):
                if event == "PostToolUse" and old and data.get("tool_name") != old.get("tool_name"):
                    return old
                self.pending.pop(session_id, None)
                return None
            if event not in ("PermissionRequest", "Notification"):
                return old
            request = {
                "id": str(uuid.uuid4()),
                "session_id": session_id,
                "created_at": now,
                "tool_name": data.get("tool_name") or "",
                "detail": self._detail(data),
                "transport": transport,
                "folder": folder,
                "pane_id": pane_id,
                "cwd": cwd,
            }
            self.pending[session_id] = request
            notice = {
                "id": str(uuid.uuid4()),
                "ts": now,
                "session_id": session_id,
                "text": f"{data.get('title') or session_id} is waiting on you — {request['detail']}",
            }
            self.notices.append(notice)
            self.notices = self.notices[-100:]
            return request

    def expire(self, ttl=600):
        now = time.time()
        with self.lock:
            expired = [session_id for session_id, request in self.pending.items() if now - request["created_at"] > ttl]
            for session_id in expired:
                self.pending.pop(session_id, None)
            self.notices = [notice for notice in self.notices if now - notice["ts"] <= ttl]

    def answer(self, session_id, request_id, decision, dry_run=False):
        with self.lock:
            request = self.pending.get(session_id)
            if not request or request["id"] != request_id:
                return {"ok": False, "error": "stale_request", "message": "Request is no longer pending"}
            self.pending.pop(session_id)
        result = send(request, decision, dry_run, self.notes)
        if not result["ok"]:
            with self.lock:
                self.pending[session_id] = request
        return result

TMUX = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
IDE_LOCK_DIR = Path.home() / ".claude" / "ide"
CODE_CLI = shutil.which("code") or "/usr/local/bin/code"
FOCUS_SETTLE_SECONDS = 0.7
FOCUS_SETTLE_PANEL = 0.35
FRONTMOST_SCRIPT = 'tell application "System Events" to get name of first process whose frontmost is true'
# claude-vscode.focus, bound to this chord in keybindings.json, reveals the panel and moves
# DOM focus onto a pending permission card, so the Return/Escape that follows lands on the
# prompt's own key handler instead of a random editor. key code 0 = "a".
FOCUS_KEYSTROKE = 'tell application "System Events" to key code 0 using {command down, option down, control down, shift down}'


def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (TypeError, ValueError, ProcessLookupError, PermissionError):
        return False


def vscode_workspace_for(cwd):
    """Workspace folder of a live VS Code window that contains `cwd`, or None.

    System Events cannot enumerate Electron windows reliably, so the IDE lock files
    (written by the Claude extension) are the source of truth for open windows.
    """
    target = os.path.realpath(cwd or "")
    if not target:
        return None
    for lock in IDE_LOCK_DIR.glob("*.lock"):
        try:
            data = json.loads(lock.read_text())
        except (OSError, ValueError):
            continue
        if not pid_alive(data.get("pid")):
            continue
        for folder in data.get("workspaceFolders") or []:
            workspace = os.path.realpath(str(folder))
            if target == workspace or target.startswith(workspace + os.sep):
                return workspace
    return None

def _run(command, runner):
    try:
        return runner(command), None
    except Exception as error:
        return None, str(error)

def send(request, decision, dry_run=False, notes=None, runner=None):
    notes = notes if notes is not None else {}
    transport = request.get("transport")
    if transport == "tmux":
        pane = request.get("pane_id", "")
        if not re.fullmatch(r"%\d+", pane):
            return {"ok": False, "error": "no_transport", "message": "Invalid tmux pane"}
        key = "Enter" if decision == "approve" else "Escape"
        command = [TMUX, "send-keys", "-t", pane, key]
        if dry_run:
            return {"ok": True, "message": "dry run", "command": command}
        execute = runner
        if execute is None:
            execute = lambda value: subprocess.run(value, capture_output=True, text=True, timeout=5)
        result, error = _run(command, execute)
        if result is None:
            return {"ok": False, "error": "failed", "message": error}
        if result.returncode != 0:
            return {"ok": False, "error": "failed", "message": result.stderr.strip() or "Transport failed"}
        return {"ok": True, "message": "approved" if decision == "approve" else "denied"}
    if transport != "vscode-panel":
        return {"ok": False, "error": "no_transport", "message": "This session cannot accept approval"}
    folder = str(request.get("folder") or "")
    workspace = vscode_workspace_for(request.get("cwd") or "")
    if not workspace:
        return {"ok": False, "error": "no_window", "message": f"No open VS Code window has {folder} — open it, then retry"}
    key = "36" if decision == "approve" else "53"
    focus = [CODE_CLI, "--reuse-window", workspace]
    frontmost = ["osascript", "-e", FRONTMOST_SCRIPT]
    focus_prompt = ["osascript", "-e", FOCUS_KEYSTROKE]
    inject = ["osascript", "-e", f'tell application "System Events" to key code {key}']
    if dry_run:
        return {"ok": True, "message": "dry run", "command": [focus, frontmost, focus_prompt, inject]}
    execute = runner
    if execute is None:
        execute = lambda value: subprocess.run(value, capture_output=True, text=True, timeout=10)
    result, error = _run(focus, execute)
    if result is None:
        return {"ok": False, "error": "failed", "message": error}
    if result.returncode != 0:
        return {"ok": False, "error": "failed", "message": result.stderr.strip() or "VS Code did not accept the focus request"}
    if runner is None:
        time.sleep(FOCUS_SETTLE_SECONDS)
    result, error = _run(frontmost, execute)
    if result is None:
        return {"ok": False, "error": "failed", "message": error}
    if (result.stdout or "").strip() != "Code":
        return {"ok": False, "error": "no_window", "message": "VS Code did not come to the front — click into it, then retry"}
    result, error = _run(focus_prompt, execute)
    if result is None:
        return {"ok": False, "error": "failed", "message": error}
    if result.returncode != 0:
        return _transport_error(result, request, notes, "Could not focus the VS Code prompt")
    if runner is None:
        time.sleep(FOCUS_SETTLE_PANEL)
    result, error = _run(inject, execute)
    if result is None:
        return {"ok": False, "error": "failed", "message": error}
    if result.returncode != 0:
        return _transport_error(result, request, notes, "Transport failed")
    notes.pop(request.get("session_id", ""), None)
    return {"ok": True, "message": "approved" if decision == "approve" else "denied"}

def _transport_error(result, request, notes, fallback):
    stderr = result.stderr or ""
    if _ACCESSIBILITY_RE.search(stderr):
        notes[request.get("session_id", "")] = "Accessibility permission required"
        return {"ok": False, "error": "accessibility", "message": ACCESSIBILITY_MESSAGE}
    return {"ok": False, "error": "failed", "message": stderr.strip() or fallback}
