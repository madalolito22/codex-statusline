#!/usr/bin/env python3
"""Codex CLI statusline provider (MCP over stdio).

Port of claude-code-statusline for the OpenAI Codex CLI. Shows in the Codex
footer: tracked repos with branch/dirty/ahead-behind, model, context window
usage, and the 5-hour / weekly rate limits with time until reset.

Codex does not run a command per render like Claude Code does. Instead it
talks to this process over newline-delimited JSON-RPC (MCP), reads the
`ui://codex-statusline/footer` resource once per second, and passes the
current thread snapshot in `params._meta["com.openai/codex-statusline-state"]`.
Each read must answer within one second, so git status is refreshed in a
background thread and served from a cache.

Register it with:
    codex mcp add codex-statusline -- python -u /absolute/path/to/statusline.py
then enable "Custom status line" in /experimental, restart Codex, and pick it
in /statusline.
"""

import json
import os
import subprocess
import sys
import threading
import time

# --- Edit this list with the repos you want tracked ---
# Can also be overridden with the CODEX_STATUSLINE_REPOS environment variable
# (paths separated by ";" on Windows, ":" elsewhere).
REPOS = [
    r"C:\path\to\repo-one",
    r"C:\path\to\repo-two",
    r"C:\path\to\repo-three",
]

COMPACT_WARNING_THRESHOLD = 70
GIT_REFRESH_SECONDS = 5
GIT_TIMEOUT_SECONDS = 3

SERVER_NAME = "codex-statusline"
URI = "ui://codex-statusline/footer"
TOOL = {
    "name": "statusline",
    "title": "Context, repos & rate limits",
    "description": "Show tracked git repos, context window usage and rate limits in the Codex footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}


def configured_repos():
    env = os.environ.get("CODEX_STATUSLINE_REPOS")
    if env:
        return [p for p in env.split(os.pathsep) if p.strip()]
    return REPOS


# --- Per-repo branch, dirty flag, ahead/behind (cached) ---

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _git(repo_path, *args):
    try:
        result = subprocess.run(
            ["git", "-C", repo_path, *args],
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT_SECONDS,
            stdin=subprocess.DEVNULL,
            creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def repo_label(repo_path):
    if not os.path.isdir(repo_path):
        return None
    repo_name = os.path.basename(os.path.normpath(repo_path))
    branch = _git(repo_path, "branch", "--show-current")
    if not branch:
        return f"[{repo_name}:?]"

    # Ahead/behind vs upstream. Uses the last local fetch, does NOT fetch over the network.
    ahead_behind = ""
    parts = _git(repo_path, "rev-list", "--left-right", "--count", "@{u}...HEAD").split()
    if len(parts) == 2 and all(p.isdigit() for p in parts):
        behind, ahead = int(parts[0]), int(parts[1])
        pieces = []
        if ahead > 0:
            pieces.append(f"^{ahead}")
        if behind > 0:
            pieces.append(f"v{behind}")
        if pieces:
            ahead_behind = " " + " ".join(pieces)

    dirty = "*" if _git(repo_path, "status", "--porcelain") else ""
    return f"[{repo_name}:{branch}{dirty}{ahead_behind}]"


class RepoCache:
    def __init__(self, repos):
        self._repos = repos
        self._labels = []
        self._lock = threading.Lock()

    def labels(self):
        with self._lock:
            return list(self._labels)

    def refresh(self):
        labels = [label for label in map(repo_label, self._repos) if label]
        with self._lock:
            self._labels = labels

    def run_forever(self):
        while True:
            try:
                self.refresh()
            except Exception:  # never let the cache thread die
                pass
            time.sleep(GIT_REFRESH_SECONDS)


# --- Rendering ---


def color_for_pct(p):
    if p >= 80:
        return "red"
    if p >= 50:
        return "yellow"
    return "green"


def colored(color, text, bold=False):
    props = {"color": color}
    if bold:
        props["weight"] = "bold"
    return {"type": "text", "props": props, "children": [text]}


def format_time_left(epoch_seconds, now):
    if not isinstance(epoch_seconds, (int, float)):
        return ""
    diff = int(epoch_seconds - now)
    if diff <= 0:
        return ""
    return f" (resets {diff // 3600}h{(diff % 3600) // 60}m)"


def pick_rate_limit_windows(state):
    """Return (five_hour_window, weekly_window) from the account rate limits.

    Mirrors Codex's own footer: prefer the snapshot with limit_id "codex" and
    classify windows by duration, falling back to primary/secondary.
    """
    snapshots = (state.get("account") or {}).get("rate_limits") or []
    snapshot = next((s for s in snapshots if s.get("limit_id") == "codex"), None)
    if snapshot is None and snapshots:
        snapshot = snapshots[0]
    if not snapshot:
        return None, None

    windows = [w for w in (snapshot.get("primary_limit"), snapshot.get("secondary_limit")) if w]
    five_hour = weekly = None
    for w in windows:
        minutes = w.get("window_minutes")
        if isinstance(minutes, (int, float)):
            if minutes >= 7 * 24 * 60 - 60 and weekly is None:
                weekly = w
            elif minutes <= 6 * 60 and five_hour is None:
                five_hour = w
    if five_hour is None and weekly is None:
        five_hour = snapshot.get("primary_limit")
        weekly = snapshot.get("secondary_limit")
    return five_hour, weekly


def rate_limit_part(label, window, now):
    if not window or not isinstance(window.get("used_percent"), (int, float)):
        return [f"{label}:-"]
    pct = int(window["used_percent"])
    return [colored(color_for_pct(pct), f"{label}:{pct}%"), format_time_left(window.get("resets_at"), now)]


def render(state, repo_labels, now=None):
    now = time.time() if now is None else now
    thread = state.get("thread") or {}

    model_info = thread.get("model") or {}
    model = model_info.get("display_name") or "Codex"
    if model_info.get("reasoning_level"):
        model = f"{model} {model_info['reasoning_level']}"

    ctx = (thread.get("usage") or {}).get("context") or {}
    used = ctx.get("used_tokens") or 0
    limit = ctx.get("context_window_size")
    pct = ctx.get("used_percentage")
    if not isinstance(pct, (int, float)):
        pct = (used * 100 / limit) if limit else 0
    pct = int(pct)

    if pct >= COMPACT_WARNING_THRESHOLD:
        # Codex strips ANSI escapes (no native blink), but it re-reads the
        # footer every second, so alternate the style to emulate blinking.
        blink_on = int(now) % 2 == 0
        bar = colored("red" if blink_on else "white", "COMPACT RECOMMENDED!", bold=blink_on)
    else:
        filled = max(0, min(10, pct // 10))
        bar = "#" * filled + "-" * (10 - filled)

    limit_str = str(limit) if limit else "?"
    line = [
        f"[{model}] Ctx: {used}/{limit_str} (",
        colored(color_for_pct(pct), f"{pct}%"),
        ") [",
        bar,
        "]",
    ]

    five_hour, weekly = pick_rate_limit_windows(state)
    if five_hour or weekly:
        line.append(" | ")
        line.extend(rate_limit_part("5h", five_hour, now))
        line.append(" ")
        line.extend(rate_limit_part("wk", weekly, now))

    line = [part for part in line if part != ""]
    # Codex only accepts text, link, row, bold, italic and underline elements.
    # An unknown type such as "col" makes it reject the tree (failure=Read(Tree))
    # and stop polling, so lay everything out in one wrapping row.
    items = [{"type": "text", "props": {"color": "status-branch"}, "children": [label]} for label in repo_labels]
    items.append({"type": "text", "children": line})
    return {"type": "row", "props": {"gap": 1, "wrap": "wrap"}, "children": items}


# --- MCP plumbing ---


def respond(method, params, cache):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": SERVER_NAME, "version": "1.0.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {"content": [{"type": "text", "text": f"The statusline resource is {URI}."}]}
    if method == "resources/list":
        return {"resources": [{"name": "footer", "uri": URI, "mimeType": "application/json"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = (params.get("_meta") or {}).get("com.openai/codex-statusline-state") or {}
        tree = render(state, cache.labels())
        return {
            "contents": [
                {"uri": URI, "mimeType": "application/json", "text": json.dumps(tree, ensure_ascii=False)}
            ]
        }
    raise KeyError(method)


def main():
    cache = RepoCache(configured_repos())
    threading.Thread(target=cache.run_forever, daemon=True).start()

    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue  # notification
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params") or {}, cache)
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
