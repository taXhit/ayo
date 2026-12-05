import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .approval import CODE_CLI, TMUX, Approvals, vscode_workspace_for
from .sessions import discover

PORT = int(os.environ.get("AYO_PORT", "8777"))
approvals = Approvals()
hooks = {}
BIN = Path(__file__).resolve().parents[1] / "bin"
HOOK_CMD = f"AYO_PORT={PORT} {shlex.quote(str(BIN / 'agent-hook'))}"
CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
STATUSLINE_WRAPPER = f"AYO_PORT={PORT} {shlex.quote(str(BIN / 'agent-statusline'))}"
STATUSLINE_ORIGINAL = Path.home() / ".local/share/ayo/statusline.original"
VSCODE_KEYBINDINGS = Path.home() / "Library/Application Support/Code/User/keybindings.json"
FOCUS_BINDING = {"key": "cmd+alt+ctrl+shift+a", "command": "claude-vscode.focus"}
_settings_seen_mtime = -1.0


def atomic_write(path, text):
    normalized = text.rstrip("\n") + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name("." + path.name + ".tmp")
    temporary.write_text(normalized)
    os.replace(temporary, path)


def expected_claude_hooks():
    def group(event, matcher=None):
        handler = {"type": "command", "command": f"{HOOK_CMD} claude {event}", "timeout": 5, "async": True}
        result = {"hooks": [handler]}
        if matcher:
            result["matcher"] = matcher
        return [result]

    events = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "PermissionDenied", "Stop")
    result = {event: group(event) for event in events}
    result["Notification"] = group("Notification", "permission_prompt")
    result["SessionEnd"] = [{"hooks": [{"type": "command", "command": f"{HOOK_CMD} claude SessionEnd", "timeout": 2}]}]
    return result


def heal_claude_settings():
    global _settings_seen_mtime
    try:
        mtime = CLAUDE_SETTINGS.stat().st_mtime
        if mtime == _settings_seen_mtime:
            return
        data = json.loads(CLAUDE_SETTINGS.read_text())
    except (OSError, ValueError):
        return
    _settings_seen_mtime = mtime
    changed = False
    wanted = expected_claude_hooks()
    current_hooks = data.get("hooks") or {}
    if any(current_hooks.get(event) != value for event, value in wanted.items()):
        current_hooks.update(wanted)
        data["hooks"] = current_hooks
        changed = True
    current_command = (data.get("statusLine") or {}).get("command")
    if current_command != STATUSLINE_WRAPPER:
        if current_command and not STATUSLINE_ORIGINAL.exists():
            atomic_write(STATUSLINE_ORIGINAL, current_command)
        data["statusLine"] = {"type": "command", "command": STATUSLINE_WRAPPER}
        changed = True
    if not changed:
        return
    atomic_write(CLAUDE_SETTINGS, json.dumps(data, indent=2))
    _settings_seen_mtime = CLAUDE_SETTINGS.stat().st_mtime


def heal_codex_hooks():
    path = Path.home() / ".codex" / "hooks.json"
    if path.exists():
        return
    events = ("SessionStart", "UserPromptSubmit", "PreToolUse", "PermissionRequest", "Stop", "Interrupt")
    wanted = {event: [{"type": "command", "command": f"{HOOK_CMD} codex {event}", "timeout": 5, "async": True}] for event in events}
    wanted["SessionEnd"] = [{"type": "command", "command": f"{HOOK_CMD} codex SessionEnd", "timeout": 1}]
    payload = {"description": f"AYO! dashboard — reports session state to http://127.0.0.1:{PORT}", "hooks": wanted}
    try:
        atomic_write(path, json.dumps(payload, indent=2))
    except OSError:
        return


def _strip_jsonc(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
    text = re.sub(r"(^|\s)//[^\n]*", r"\1", text)
    text = re.sub(r",(\s*[\]}])", r"\1", text)
    return text


def heal_vscode_keybindings():
    """Bind a chord to claude-vscode.focus so AYO! can focus a pending panel permission card
    before answering it. Non-destructive: never rewrites a file it cannot parse as a JSON
    array, and rewrites at most once."""
    path = VSCODE_KEYBINDINGS
    try:
        if path.exists():
            data = json.loads(_strip_jsonc(path.read_text()))
            if not isinstance(data, list):
                return
        else:
            data = []
    except (OSError, ValueError):
        return
    if any(isinstance(item, dict) and item.get("command") == FOCUS_BINDING["command"] and item.get("key") == FOCUS_BINDING["key"] for item in data):
        return
    data.append(FOCUS_BINDING)
    try:
        atomic_write(path, json.dumps(data, indent=2))
    except OSError:
        return


def _json(handler, value, code=200):
    body = json.dumps(value).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _session_record(record_id):
    for record in discover(hooks, approvals.pending):
        if record["id"] == record_id:
            return record
    return None


def _expire_hooks():
    cutoff = time.time() - 6 * 3600
    for session_id, state in list(hooks.items()):
        if state.get("ts", 0) < cutoff:
            hooks.pop(session_id, None)


def ingest(agent, event, data):
    _expire_hooks()
    session_id = str(data.get("session_id") or data.get("thread_id") or "")
    if not session_id:
        return
    state = hooks.setdefault(session_id, {"agent": agent, "state": "idle", "cwd": "", "ts": time.time()})
    state["ts"] = time.time()
    state["cwd"] = data.get("cwd") or state["cwd"]
    if event == "StatusLine":
        if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id):
            snapshot_dir = Path.home() / ".local/share/ayo/statusline"
            snapshot = {
                "cost_usd": (data.get("cost") or {}).get("total_cost_usd"),
                "model": (data.get("model") or {}).get("id"),
                "context_pct": (data.get("context_window") or {}).get("used_percentage"),
                "ts": state["ts"],
            }
            atomic_write(snapshot_dir / f"{session_id}.json", json.dumps(snapshot))
    elif event in ("PermissionRequest", "Notification"):
        state["state"] = "waiting"
        record = _session_record(f"{agent}:{session_id}")
        approvals.event(
            f"{agent}:{session_id}",
            event,
            data,
            (record or {}).get("transport", "none"),
            (record or {}).get("folder", ""),
            (record or {}).get("pane_id"),
            (record or {}).get("cwd", ""),
        )
    elif event in ("UserPromptSubmit", "PreToolUse"):
        state["state"] = "busy"
    elif event in ("Stop", "SessionStart", "PermissionDenied", "Interrupt", "SessionEnd"):
        state["state"] = "idle"


def apps():
    result = []
    entries = (
        ("app:claude", "Claude desktop", "/Applications/Claude.app/Contents/MacOS/Claude"),
        ("app:chatgpt", "ChatGPT desktop", "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"),
    )
    for app_id, title, executable in entries:
        try:
            running = bool(subprocess.run(["pgrep", "-f", executable], capture_output=True, text=True, timeout=2).stdout.strip())
        except (OSError, subprocess.SubprocessError):
            running = False
        result.append({"id": app_id, "title": title, "state": "running" if running else "stopped"})
    return result


def jump(record, dry_run=False):
    transport = record.get("transport")
    folder = record.get("folder", "")
    if record.get("id") == "app:claude":
        commands = [["osascript", "-e", 'tell application id "com.anthropic.claudefordesktop" to activate']]
        message = "focused Claude desktop"
    elif record.get("id") == "app:chatgpt":
        commands = [["osascript", "-e", 'tell application id "com.openai.codex" to activate']]
        message = "focused ChatGPT desktop"
    elif transport == "none":
        commands = [["osascript", "-e", 'tell application id "com.googlecode.iterm2" to activate']]
        message = "focused iTerm2"
    elif transport in ("vscode-panel", "codex-panel"):
        workspace = vscode_workspace_for(record.get("cwd", ""))
        if workspace:
            commands = [[CODE_CLI, "--reuse-window", workspace]]
        else:
            commands = [["osascript", "-e", 'tell application id "com.microsoft.VSCode" to activate']]
        message = "focused VS Code"
    elif transport == "tmux":
        name = str(record.get("tmux_name") or "")
        try:
            list_clients = [TMUX, "list-clients", "-F", "#{client_tty}\t#{client_control_mode}"]
            output = subprocess.run(list_clients, capture_output=True, text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            output = ""
        clients = [line.split("\t")[0] for line in output.splitlines() if line.endswith("\t1")]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
            return {"ok": False, "error": "failed", "message": "Invalid tmux session name"}
        if clients:
            commands = [[TMUX, "switch-client", "-c", client, "-t", f"={name}"] for client in clients]
            commands.append(["osascript", "-e", 'tell application id "com.googlecode.iterm2" to activate'])
            message = "jumped to " + name
        else:
            # iTerm2 runs this without a login shell, so the tmux path must be absolute.
            attach = f'create window with default profile command "{TMUX} -CC attach -t ={name}"'
            commands = [["osascript", "-e", f'tell application "iTerm"\n activate\n {attach}\nend tell']]
            message = "opened iTerm2 on " + name
    else:
        return {"ok": False, "error": "not_found", "message": "Session not found"}
    if dry_run:
        return {"ok": True, "message": "dry run", "commands": commands}
    for command in commands:
        subprocess.run(command, capture_output=True, text=True, timeout=5)
    return {"ok": True, "message": message}


def rows():
    approvals.expire()
    _expire_hooks()
    records = discover(hooks, approvals.pending)
    with approvals.lock:
        for record in records:
            pending = approvals.pending.get(record["id"])
            if pending:
                pending.update(
                    transport=record["transport"],
                    folder=record["folder"],
                    pane_id=record.get("pane_id"),
                    cwd=record.get("cwd", ""),
                )
                record["pending"] = pending
            record["can_jump"] = True
            record["can_approve"] = bool(record["pending"]) and record["transport"] in ("tmux", "vscode-panel")
            record["note"] = approvals.notes.get(record["id"])
    return records

class LocalHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _failure(self, error):
        import traceback
        traceback.print_exc(file=sys.stderr)
        if not self.wfile.closed:
            _json(
                self,
                {"ok": False, "error": "failed", "message": type(error).__name__},
                500,
            )

    def do_GET(self):
        try:
            self._do_get()
        except Exception as error:
            self._failure(error)

    def _do_get(self):
        if self.path.startswith("/fonts/"):
            name = self.path.split("/", 2)[-1]
            path = Path(__file__).resolve().parent.parent / "fonts" / name
            if name not in {"FiraMono-Regular.ttf", "FiraMono-Medium.ttf", "FiraMono-Bold.ttf"} or not path.exists():
                self.send_error(404)
                return
            body = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "font/ttf")
            self.send_header("Cache-Control", "max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/health":
            _json(self, {"ok": True})
            return
        if self.path == "/api/sessions":
            heal_claude_settings()
            heal_codex_hooks()
            heal_vscode_keybindings()
            records = rows()
            today = time.strftime("%Y-%m-%d")
            total = sum(record["cost_usd"] or 0 for record in records if time.strftime("%Y-%m-%d", time.localtime(record["last_active"])) == today)
            _json(self, {"generated_at": time.time(), "today_cost_usd": total, "sessions": records, "apps": apps(), "notices": approvals.notices[-20:]})
            return
        if self.path == "/":
            path = Path(__file__).resolve().parent.parent / "web" / "index.html"
            body = path.read_bytes() if path.exists() else b"<html>index.html missing</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self):
        try:
            self._do_post()
        except Exception as error:
            self._failure(error)

    def _do_post(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            _json(self, {"ok": False, "error": "bad_request", "message": "Invalid Content-Length"}, 400)
            return
        if length > 1024 * 1024:
            _json(self, {"ok": False, "error": "bad_request", "message": "Request body too large"}, 400)
            return
        raw = self.rfile.read(length)
        parsed = urllib.parse.urlsplit(self.path)
        try:
            data = json.loads(raw or b"{}")
        except (ValueError, TypeError):
            _json(self, {"ok": False, "error": "bad_request", "message": "Invalid JSON"}, 400)
            return
        if not isinstance(data, dict):
            _json(self, {"ok": False, "error": "bad_request", "message": "JSON body must be an object"}, 400)
            return
        if parsed.path == "/api/hooks/event":
            query = urllib.parse.parse_qs(parsed.query)
            event = query.get("event", [data.get("hook_event_name", "unknown")])[0]
            ingest(query.get("agent", ["unknown"])[0], event, data)
            _json(self, {"ok": True})
            return
        if parsed.path == "/api/actions":
            record = next((item for item in rows() if item["id"] == data.get("id")), None)
            if not record:
                _json(self, {"ok": False, "error": "not_found", "message": "Session not found"}, 404)
                return
            if data.get("action") == "jump":
                _json(self, jump(record, data.get("dry_run", False)))
                return
            if data.get("action") in ("approve", "deny"):
                result = approvals.answer(record["id"], data.get("request_id"), data["action"])
                _json(self, result, 200 if result["ok"] else 409)
                return
            _json(self, {"ok": False, "error": "not_found", "message": "Unknown action"}, 400)
            return
        self.send_error(404)

def main():
    server = LocalHTTPServer(("127.0.0.1", PORT), Handler)
    if "--no-open" not in sys.argv:
        webbrowser.open(f"http://127.0.0.1:{PORT}/")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
