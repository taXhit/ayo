import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

HOME = Path.home()
CLAUDE = HOME / ".claude"
CODEX = HOME / ".codex"
PRICES = {"gpt-6-astra": None}
TAIL_LIMIT = 256 * 1024


def _alive(pid):
    try:
        os.kill(int(pid), 0)
    except (ValueError, ProcessLookupError, PermissionError):
        return False
    return True


def _tail(path, limit=TAIL_LIMIT):
    try:
        with path.open("rb") as stream:
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(max(0, size - limit))
            text = stream.read().decode("utf-8", "replace")
    except OSError:
        return []
    lines = text.splitlines()
    return lines[1:] if size > limit else lines


def _first_prompt(path):
    try:
        text = path.read_bytes()[:65536].decode("utf-8", "replace")
    except OSError:
        return None
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except Exception:
            continue
        if record.get("type") != "user":
            continue
        content = (record.get("message") or {}).get("content", "")
        if isinstance(content, list):
            content = " ".join(item.get("text", "") for item in content if isinstance(item, dict))
        if content:
            return " ".join(str(content).split())[:60]
    return None


def _statusline_snapshot(session_id):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", session_id):
        return {}
    path = HOME / ".local/share/ayo/statusline" / f"{session_id}.json"
    try:
        snapshot = json.loads(path.read_text())
        if time.time() - float(snapshot.get("ts", 0)) > 7 * 86400:
            return {}
        if not isinstance(snapshot, dict):
            return {}
        return snapshot
    except (OSError, ValueError, TypeError):
        return {}


def transcript(session_id):
    paths = list((CLAUDE / "projects").glob(f"*/{session_id}.jsonl"))
    if not paths:
        return None
    path = paths[0]
    title = model = cost = None
    for line in _tail(path):
        try:
            record = json.loads(line)
        except Exception:
            continue
        if record.get("type") == "ai-title":
            title = record.get("aiTitle") or title
        elif record.get("type") == "cost-state":
            cost = record.get("totalCostUSD", cost)
        elif record.get("type") == "assistant":
            model = (record.get("message") or {}).get("model") or model
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    return {"path": path, "title": title, "model": model, "cost": cost, "mtime": mtime}


def _record(session_id, agent, title, state, cwd, model, last_active, cost, note, transport, pane, pending=None, context_pct=None, tmux_name=""):
    folder = Path(cwd or "?").name
    return {
        "id": f"{agent}:{session_id}",
        "agent": agent,
        "title": title or folder,
        "state": state,
        "cwd": cwd or "",
        "folder": folder,
        "model": model,
        "last_active": last_active,
        "cost_usd": cost,
        "cost_note": note,
        "transport": transport,
        "pane_id": pane,
        "tmux_name": tmux_name,
        "pending": pending,
        "note": None,
        "context_pct": context_pct,
    }


def re_pane(value):
    if not value:
        return False
    pane = value.rsplit(".", 1)[-1]
    return bool(re.fullmatch(r"%\d+", pane))


def claude_rows(hooks=None, pending=None):
    rows = []
    root = CLAUDE / "sessions"
    files = root.glob("*.json") if root.is_dir() else []
    for path in files:
        try:
            registry = json.loads(path.read_text())
            registry_mtime = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        session_id = str(registry.get("sessionId") or "")
        if not session_id or not _alive(registry.get("pid")):
            continue
        if registry.get("kind") == "bg" and not registry.get("name"):
            continue
        record = transcript(session_id)
        cwd = registry.get("cwd", "")
        tmux_spec = registry.get("tmux") or ""
        tmux_name = tmux_spec.split(":", 1)[0] if ":" in tmux_spec else ""
        pane = tmux_spec.rsplit(".", 1)[-1] if re_pane(tmux_spec) else None
        hook = (hooks or {}).get(session_id, {})
        pending_request = (pending or {}).get(f"claude:{session_id}")
        snapshot = _statusline_snapshot(session_id)
        title = None
        if registry.get("nameSource") in (None, "auto"):
            title = registry.get("name")
        if not title and record:
            title = record.get("title")
        if not title and record:
            title = _first_prompt(record["path"])
        if not title:
            title = registry.get("name") or Path(cwd or "?").name
        cost = snapshot.get("cost_usd")
        if cost is None:
            cost = (record or {}).get("cost")
        model = snapshot.get("model") or (record or {}).get("model")
        context_pct = snapshot.get("context_pct")
        if pane:
            transport = "tmux"
        elif registry.get("entrypoint") == "claude-vscode":
            transport = "vscode-panel"
        else:
            transport = "none"
        note = None if cost is not None else "no data"
        if pending_request:
            state = "waiting"
        else:
            state = registry.get("status") or hook.get("state") or "idle"
        rows.append(
            _record(
                session_id,
                "claude",
                title,
                state,
                cwd,
                model,
                registry_mtime,
                cost,
                note,
                transport,
                pane,
                pending_request,
                context_pct,
                tmux_name,
            )
        )
    return rows


def codex_rows(hooks=None, pending=None, prices=None):
    prices = prices or PRICES
    rows = []
    now = time.time()
    database = CODEX / "state_5.sqlite"
    connection = None
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        query = connection.execute("select id,title,name,cwd,model,tokens_used,first_user_message,archived,updated_at_ms,source from threads")
        for row in query:
            if "subagent" in str(row["source"] or "").lower():
                continue
            last_active = (row["updated_at_ms"] or 0) / 1000
            if row["archived"] and time.strftime("%Y-%m-%d", time.localtime(last_active)) != time.strftime("%Y-%m-%d"):
                continue
            session_id = str(row["id"])
            hook = (hooks or {}).get(session_id, {})
            live = bool(hook) or now - last_active < 600
            if not live and time.strftime("%Y-%m-%d", time.localtime(last_active)) != time.strftime("%Y-%m-%d"):
                continue
            model = row["model"]
            price = prices.get(model)
            if price is not None:
                cost = (row["tokens_used"] or 0) * price / 1e6
            else:
                cost = None
            pending_request = (pending or {}).get(f"codex:{session_id}")
            if pending_request:
                state = "waiting"
            elif hook.get("state") == "busy":
                state = "busy"
            elif live:
                state = "idle"
            else:
                state = "done"
            note = None if cost is not None else "unknown model"
            title = row["title"] or row["name"] or row["first_user_message"]
            rows.append(_record(session_id, "codex", title, state, row["cwd"], model, last_active, cost, note, "codex-panel", None, pending_request))
    except Exception as error:
        print(f"codex discovery: {error}", file=sys.stderr)
    finally:
        if connection is not None:
            connection.close()
    return rows


def discover(hooks=None, pending=None):
    return claude_rows(hooks, pending) + codex_rows(hooks, pending)
