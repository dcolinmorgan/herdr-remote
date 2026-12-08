"""herdr-core (`hc` + optional `herdr-app`) backend adapter for herdr-remote.

Herdr Desktop separates execution (`herdr-core`, controlled via `hc` and its JSON-RPC pipe
`hc connect`) from window layout (`herdr-app`). Classic `herdr` combined both behind
`herdr pane/workspace/tab/agent ...`.

This module speaks JSON-RPC over `hc connect` (locally or over SSH) and projects `hc`'s
`Terminal` records and OSC 7501 status reports onto the exact JSON shapes `herdr_relay.py`
already validates and broadcasts, keeping the wire protocol unchanged for every client.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import time

# Known interactive coding-agent binaries when a program has not emitted an OSC 7501 `app` name yet.
KNOWN_AGENT_BINARIES = frozenset({
    "claude",
    "claude-code",
    "codex",
    "pi",
    "omp",
    "opencode",
    "gemini",
    "aider",
    "hermes",
    "kimi",
    "kimi-cli",
    "goose",
    "amp",
    "cursor-agent",
    "droid",
})

# Key-name translation from herdr / relay `SAFE_SPECIAL_KEYS` spellings to `hc keys` (`terminal.keys`).
HC_KEY_MAP = {
    "enter": "enter",
    "return": "enter",
    "escape": "esc",
    "esc": "esc",
    "tab": "tab",
    "btab": "shift+tab",
    "bspace": "backspace",
    "backspace": "backspace",
    "space": "space",
    "up": "up",
    "down": "down",
    "left": "left",
    "right": "right",
    "home": "home",
    "end": "end",
    "pageup": "pageup",
    "pgup": "pageup",
    "pagedown": "pagedown",
    "pgdn": "pagedown",
    "delete": "delete",
    "dc": "delete",
}

_SNAPSHOT_TTL_SECONDS = 0.5
_snapshot_lock = threading.Lock()
_snapshot_cache: dict[str, tuple[float, list[dict]]] = {}

_SAFE_ID_CHARS = re.compile(r"[^A-Za-z0-9:_.-]+")
_LOCAL_ADDR_RE = re.compile(r"^t[0-9a-z]+$")


def encode_pane_id(address: str) -> str:
    """Map an `hc` terminal address (`t7` or `machine/t7`) to a relay-safe `pane_id`.

    `herdr_relay.ID_PATTERN` forbids `/` so client DOM attributes and upload folder keys stay
    path-separator-free. Federated `hc` addresses (`machine/t7`) become `machine:t7`; local
    addresses (`t7`) carry no colon and pass through unchanged.
    """
    addr = str(address or "").strip()
    if "/" in addr:
        machine, _, term = addr.partition("/")
        if machine and term and "/" not in term:
            return f"{machine}:{term}"
    return addr


def decode_pane_id(pane_id: str) -> str:
    """Inverse of `encode_pane_id`: restore `machine/t7` for federated `hc` addresses."""
    raw = str(pane_id or "").strip()
    if ":" in raw:
        machine, _, term = raw.partition(":")
        if machine and _LOCAL_ADDR_RE.fullmatch(term):
            return f"{machine}/{term}"
    return raw


def is_federated_pane_id(pane_id: str) -> bool:
    """True when `pane_id` names a terminal on an `hc machine add` peer (`machine:t7`)."""
    return "/" in decode_pane_id(pane_id)


def _safe_group_token(raw: str, prefix: str = "hc") -> str:
    cleaned = _SAFE_ID_CHARS.sub("-", (raw or "").strip()).strip("-")
    if not cleaned:
        return f"{prefix}:default"
    return f"{prefix}:{cleaned}"[:120]


def _binary_basename(argv_or_name) -> str:
    if isinstance(argv_or_name, list) and argv_or_name:
        head = str(argv_or_name[0] or "")
    elif isinstance(argv_or_name, str):
        head = argv_or_name.strip().split()[0] if argv_or_name.strip() else ""
    else:
        return ""
    base = os.path.basename(head.replace("\\", "/")).lower()
    if base.endswith(".exe") or base.endswith(".cmd"):
        base = base[:-4]
    return base


def terminal_harness(terminal: dict) -> str:
    """Return the coding-agent harness name for an `hc` Terminal, or `""` for a plain shell."""
    status = terminal.get("status")
    if isinstance(status, dict):
        app = str(status.get("app") or "").strip()
        if app:
            return app

    labels = terminal.get("labels") if isinstance(terminal.get("labels"), dict) else {}
    for key in ("agent", "herdr.agent"):
        val = str(labels.get(key) or "").strip()
        if val:
            return val

    fg = terminal.get("foreground") if isinstance(terminal.get("foreground"), dict) else {}
    for candidate in (
        _binary_basename(fg.get("name")),
        _binary_basename(fg.get("argv")),
        _binary_basename(terminal.get("argv")),
    ):
        if candidate in KNOWN_AGENT_BINARIES:
            return candidate

    template = str(terminal.get("template") or "").strip()
    if template:
        return template

    if terminal.get("reported"):
        return "agent"
    return ""


def terminal_status(terminal: dict, harness: str) -> str:
    """Map OSC 7501 `status.state` onto the relay's status vocabulary."""
    status = terminal.get("status")
    if isinstance(status, dict):
        state = str(status.get("state") or "").strip().lower()
        if state in {"working", "blocked", "done", "idle"}:
            return state
        if state == "error":
            return "blocked" if status.get("kind") else "idle"
    return "idle" if harness else "unknown"


def _strip_shell_title(title: str) -> str:
    text = str(title or "").strip()
    if not text:
        return ""
    # Shell prompts commonly stamp `user@host: ~/path` on OSC 0/2; drop those so cwd wins.
    left = text.split(":", 1)[0] if ":" in text else ""
    if left and "@" in left and " " not in left and "/" not in left:
        return ""
    return text


def _terminal_cwd(terminal: dict) -> str:
    fg = terminal.get("foreground")
    if isinstance(fg, dict) and fg.get("cwd"):
        return str(fg["cwd"])
    return str(terminal.get("cwd") or "")


def _split_where(where: str) -> tuple[str, str]:
    """Parse `herdr-app`'s `labels.where` (`"<space> / <tab>"`) into `(space_label, tab_label)`."""
    raw = str(where or "").strip()
    if not raw:
        return "", ""
    if " / " in raw:
        space_label, _, tab_label = raw.rpartition(" / ")
        return space_label.strip(), tab_label.strip()
    return raw, ""


def _space_and_tab_for(terminal: dict) -> tuple[str, str, str, str]:
    """Return `(workspace_id, workspace_label, tab_id, tab_label)` for an `hc` Terminal."""
    labels = terminal.get("labels") if isinstance(terminal.get("labels"), dict) else {}
    ws_id = str(labels.get("herdr.space") or "").strip()
    tab_id = str(labels.get("herdr.tab") or "").strip()
    ws_label, tab_label = _split_where(labels.get("where", ""))

    cwd = _terminal_cwd(terminal)
    project = posixpath.basename(cwd.rstrip("/")) if cwd else ""
    address = str(terminal.get("address") or "")
    machine = address.split("/", 1)[0] if "/" in address else ""

    if not ws_id:
        basis = f"{machine}-{project}" if machine and project else (project or machine or "main")
        ws_id = _safe_group_token(basis, prefix="hc-space")
    if not ws_label:
        ws_label = f"{machine}:{project}" if machine and project else (project or machine or "herdr-core")
    if not tab_id:
        tab_id = f"{ws_id}:t1"[:128]
    if not tab_label:
        tab_label = "1"
    return ws_id, ws_label, tab_id, tab_label


def project_terminals(terminals: list[dict], focused_terminal: str = "") -> dict:
    """Project `hc`'s `terminal.list` array onto herdr's `panes`, `workspaces`, `tabs`, `agents`."""
    panes: list[dict] = []
    agent_entries: list[dict] = []
    workspaces_by_id: dict[str, dict] = {}
    tabs_by_id: dict[str, dict] = {}

    for item in terminals or ():
        if not isinstance(item, dict):
            continue
        if item.get("state") and item.get("state") != "live":
            continue
        address = str(item.get("address") or "").strip()
        if not address:
            continue
        pane_id = encode_pane_id(address)
        harness = terminal_harness(item)
        status_str = terminal_status(item, harness)
        cwd = _terminal_cwd(item)
        labels = item.get("labels") if isinstance(item.get("labels"), dict) else {}
        custom_label = str(labels.get("herdr_remote.label") or item.get("name") or "").strip()
        ws_id, ws_label, tab_id, tab_label = _space_and_tab_for(item)

        status_obj = item.get("status") if isinstance(item.get("status"), dict) else {}
        raw_title = (
            str(status_obj.get("title") or "").strip()
            or str(status_obj.get("msg") or "").strip()
            or _strip_shell_title(item.get("title", ""))
        )
        is_focused = bool(focused_terminal and (address == focused_terminal or pane_id == focused_terminal))
        rows = int(item.get("rows") or 40)

        ws = workspaces_by_id.get(ws_id)
        if ws is None:
            ws = {
                "workspace_id": ws_id,
                "label": ws_label,
                "number": len(workspaces_by_id) + 1,
                "focused": False,
                "tab_count": 0,
                "pane_count": 0,
                "active_tab_id": tab_id,
                "repo": posixpath.basename(cwd.rstrip("/")) if cwd else "",
            }
            workspaces_by_id[ws_id] = ws
        ws["pane_count"] += 1
        if is_focused:
            ws["focused"] = True
            ws["active_tab_id"] = tab_id

        tab = tabs_by_id.get(tab_id)
        if tab is None:
            ws["tab_count"] += 1
            tab_num = int(tab_label) if tab_label.isdigit() else ws["tab_count"]
            tab = {
                "tab_id": tab_id,
                "workspace_id": ws_id,
                "label": tab_label,
                "number": tab_num,
                "focused": False,
                "pane_count": 0,
            }
            tabs_by_id[tab_id] = tab
        tab["pane_count"] += 1
        if is_focused:
            tab["focused"] = True

        pane_record: dict = {
            "pane_id": pane_id,
            "agent_status": status_str,
            "cwd": cwd,
            "label": custom_label,
            "workspace_id": ws_id,
            "tab_id": tab_id,
            "terminal_title_stripped": raw_title,
            "focused": is_focused,
            "scroll": {
                "max_offset_from_bottom": 1000,
                "viewport_rows": rows,
            },
        }
        if harness:
            pane_record["agent"] = harness
            if custom_label:
                agent_entries.append({"pane_id": pane_id, "name": custom_label})
        panes.append(pane_record)

    return {
        "panes": panes,
        "workspaces": list(workspaces_by_id.values()),
        "tabs": list(tabs_by_id.values()),
        "agents": agent_entries,
    }


def herdr_key_to_hc(key: str) -> str:
    """Translate one herdr/relay key token (`C-c`, `BTab`, `Enter`, `ctrl+u`) to `hc keys`."""
    raw = str(key or "")
    if raw == " ":
        return "space"
    trimmed = raw.strip()
    if not trimmed:
        return ""
    low = trimmed.lower()
    if low in HC_KEY_MAP:
        return HC_KEY_MAP[low]

    # Emacs/tmux chord forms (`C-c`, `M-x`, `S-Tab`)
    if len(trimmed) >= 3 and trimmed[1] == "-" and trimmed[0] in {"C", "c", "M", "m", "S", "s"}:
        mod_map = {"c": "ctrl", "m": "alt", "s": "shift"}
        mod = mod_map[trimmed[0].lower()]
        rest = herdr_key_to_hc(trimmed[2:])
        return f"{mod}+{rest}" if rest else ""

    if "+" in trimmed and len(trimmed) > 1:
        parts = trimmed.split("+")
        mods = []
        for mod in parts[:-1]:
            m = mod.strip().lower()
            if m in {"ctrl", "control"}:
                mods.append("ctrl")
            elif m in {"alt", "meta", "opt", "option"}:
                mods.append("alt")
            elif m == "shift":
                mods.append("shift")
            else:
                mods.append(m)
        base = herdr_key_to_hc(parts[-1])
        return "+".join([*mods, base]) if base else ""

    if len(trimmed) == 1:
        return trimmed
    return low


def text_to_hc_keys(text: str) -> list[str]:
    """Encode literal text as `terminal.keys` tokens WITHOUT appending a trailing Enter.

    `terminal.send` always presses Enter after pasting, whereas `herdr pane send-text` does not
    (callers either follow with an explicit `Enter` or leave text inside an inline TUI input box).
    """
    out: list[str] = []
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    for ch in normalized:
        if ch == " ":
            out.append("space")
        elif ch == "\n":
            out.append("enter")
        elif ch == "\t":
            out.append("tab")
        elif ch >= " ":
            out.append(ch)
    return out


def hc_rpc(
    method: str,
    params: dict | None = None,
    *,
    hc_bin: str = "hc",
    remote: str | None = None,
    remote_hc_bin: str = "hc",
    ssh_args: tuple[str, ...] | list[str] = (),
    remote_lock=None,
    timeout: float = 15.0,
) -> tuple[bool, object, str]:
    """Execute a single JSON-RPC 2.0 request over `hc connect`.

    Returns `(ok, result_or_none, error_message)`.
    """
    req = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}) + "\n"
    if remote:
        cmd = ["ssh", *ssh_args, remote, f"{shlex.quote(remote_hc_bin)} connect"]
    else:
        cmd = [hc_bin, "connect"]

    try:
        if remote and remote_lock is not None:
            with remote_lock:
                proc = subprocess.run(
                    cmd, input=req, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=timeout,
                )
        else:
            proc = subprocess.run(
                cmd, input=req, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
    except FileNotFoundError:
        return False, None, f"{cmd[0]} not found"
    except subprocess.TimeoutExpired:
        return False, None, "hc connect timed out"
    except OSError as exc:
        return False, None, str(exc)

    for line in (getattr(proc, "stdout", "") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict) or msg.get("id") != 1:
            continue
        if "error" in msg:
            err = msg["error"]
            detail = err.get("message", "hc rpc error") if isinstance(err, dict) else str(err)
            return False, None, detail
        return True, msg.get("result"), ""

    stderr = (getattr(proc, "stderr", "") or "").strip()
    return False, None, stderr or f"hc connect exited {getattr(proc, 'returncode', 1)} with no reply"


def _fetch_terminals(
    *,
    hc_bin: str,
    remote: str | None,
    remote_hc_bin: str,
    ssh_args: tuple[str, ...] | list[str],
    remote_lock,
    use_cache: bool,
) -> tuple[bool, list[dict], str]:
    host_key = remote or "local"
    now = time.monotonic()
    if use_cache:
        with _snapshot_lock:
            cached = _snapshot_cache.get(host_key)
            if cached and (now - cached[0]) <= _SNAPSHOT_TTL_SECONDS:
                return True, cached[1], ""

    ok, res, err = hc_rpc(
        "terminal.list",
        {},
        hc_bin=hc_bin,
        remote=remote,
        remote_hc_bin=remote_hc_bin,
        ssh_args=ssh_args,
        remote_lock=remote_lock,
    )
    if not ok or not isinstance(res, dict) or not isinstance(res.get("terminals"), list):
        return False, [], err or "invalid terminal.list response"
    terminals = res["terminals"]
    with _snapshot_lock:
        _snapshot_cache[host_key] = (time.monotonic(), terminals)
    return True, terminals, ""


def clear_cache(remote: str | None = None) -> None:
    """Drop cached `terminal.list` snapshot (for mutations and tests)."""
    with _snapshot_lock:
        if remote is None:
            _snapshot_cache.clear()
        else:
            _snapshot_cache.pop(remote, None)


def _completed(args: tuple[str, ...], returncode: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=list(args), returncode=returncode, stdout=stdout, stderr=stderr)


def _run_herdr_app(
    app_args: list[str],
    *,
    app_bin: str,
    remote: str | None,
    remote_app_bin: str,
    ssh_args: tuple[str, ...] | list[str],
    remote_lock,
) -> subprocess.CompletedProcess:
    if remote:
        quoted = " ".join(shlex.quote(str(a)) for a in [remote_app_bin, *app_args])
        cmd = ["ssh", *ssh_args, remote, quoted]
        try:
            if remote_lock is not None:
                with remote_lock:
                    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        except OSError as exc:
            return _completed(tuple(cmd), 1, "", str(exc))

    cmd = [app_bin, *app_args]
    try:
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
    except OSError as exc:
        return _completed(tuple(cmd), 1, "", str(exc))


def _parse_flag(args: tuple[str, ...], flag: str, default: str = "") -> str:
    for idx, val in enumerate(args):
        if val == flag and idx + 1 < len(args):
            return str(args[idx + 1])
    return default


def invoke_as_herdr(
    *args: str,
    hc_bin: str = "hc",
    remote: str | None = None,
    remote_hc_bin: str = "hc",
    app_bin: str = "herdr-app",
    remote_app_bin: str = "herdr-app",
    ssh_args: tuple[str, ...] | list[str] = (),
    remote_lock=None,
) -> subprocess.CompletedProcess:
    """Handle one `herdr` CLI invocation (`pane list`, `pane read`, `pane send-keys`, ...) via `hc`."""
    rpc_kw = {
        "hc_bin": hc_bin,
        "remote": remote,
        "remote_hc_bin": remote_hc_bin,
        "ssh_args": ssh_args,
        "remote_lock": remote_lock,
    }
    if len(args) < 2:
        return _completed(args, 1, "", "unsupported hc command")

    noun, verb = args[0], args[1]

    if (noun, verb) in {("pane", "list"), ("workspace", "list"), ("tab", "list"), ("agent", "list")}:
        use_cache = (noun, verb) != ("pane", "list")
        ok, terminals, err = _fetch_terminals(use_cache=use_cache, **rpc_kw)
        if not ok:
            return _completed(args, 1, json.dumps({"error": {"message": err}}), err)
        projected = project_terminals(terminals)
        key = {
            ("pane", "list"): "panes",
            ("workspace", "list"): "workspaces",
            ("tab", "list"): "tabs",
            ("agent", "list"): "agents",
        }[(noun, verb)]
        return _completed(args, 0, json.dumps({"result": {key: projected[key]}}))

    if (noun, verb) == ("session", "list"):
        ok, res, err = hc_rpc("server.status", {}, **rpc_kw)
        if not ok:
            return _completed(args, 1, json.dumps({"error": {"message": err}}), err)
        name = ((res or {}).get("core") or {}).get("name") or "default"
        return _completed(args, 0, json.dumps({"result": {"sessions": [{"name": name, "active": True}]}}))

    if (noun, verb) == ("pane", "process-info"):
        pane_id = _parse_flag(args[2:], "--pane")
        ok, term, err = hc_rpc("terminal.get", {"terminal": decode_pane_id(pane_id)}, **rpc_kw)
        if not ok or not isinstance(term, dict):
            return _completed(args, 1, "", err)
        fg = term.get("foreground") if isinstance(term.get("foreground"), dict) else {}
        argv = fg.get("argv") if isinstance(fg.get("argv"), list) else []
        payload = {
            "result": {
                "process_info": {
                    "foreground_processes": [
                        {
                            "name": str(fg.get("name") or ""),
                            "cmdline": " ".join(str(x) for x in argv),
                        }
                    ]
                }
            }
        }
        return _completed(args, 0, json.dumps(payload))

    if (noun, verb) == ("pane", "read") and len(args) >= 3:
        pane_id = args[2]
        terminal = decode_pane_id(pane_id)
        source = _parse_flag(args[3:], "--source", "recent")
        try:
            lines = max(0, int(_parse_flag(args[3:], "--lines", "0")))
        except ValueError:
            lines = 0
        history_lines = 0 if source == "visible" else lines
        ok, res, err = hc_rpc("terminal.read", {"terminal": terminal, "lines": history_lines}, **rpc_kw)
        if not ok or not isinstance(res, dict):
            return _completed(args, 1, "", err)
        text = str(res.get("text") or "")
        return _completed(args, 0, text)

    if (noun, verb) == ("pane", "send-keys") and len(args) >= 4:
        terminal = decode_pane_id(args[2])
        hc_keys = [mapped for raw in args[3:] if (mapped := herdr_key_to_hc(raw))]
        if not hc_keys:
            return _completed(args, 0, "")
        ok, _res, err = hc_rpc("terminal.keys", {"terminal": terminal, "keys": hc_keys}, **rpc_kw)
        clear_cache(remote or "local")
        return _completed(args, 0 if ok else 1, "", err)

    if (noun, verb) == ("pane", "send-text") and len(args) >= 4:
        terminal = decode_pane_id(args[2])
        text = args[3]
        # ANSI CSI sequences (e.g. relay's Ctrl+Home / Ctrl+End translation) map back to named keys.
        if text == "\x1b[1;5H":
            hc_keys = ["ctrl+home"]
        elif text == "\x1b[1;5F":
            hc_keys = ["ctrl+end"]
        else:
            hc_keys = text_to_hc_keys(text)
        if not hc_keys:
            return _completed(args, 0, "")
        ok, _res, err = hc_rpc("terminal.keys", {"terminal": terminal, "keys": hc_keys}, **rpc_kw)
        clear_cache(remote or "local")
        return _completed(args, 0 if ok else 1, "", err)

    if (noun, verb) == ("agent", "prompt") and len(args) >= 4:
        terminal = decode_pane_id(args[2])
        text = args[3]
        ok, _res, err = hc_rpc(
            "terminal.send",
            {"terminal": terminal, "text": text, "force": True},
            **rpc_kw,
        )
        clear_cache(remote or "local")
        return _completed(args, 0 if ok else 1, "", err)

    if (noun, verb) == ("agent", "rename") and len(args) >= 4:
        terminal = decode_pane_id(args[2])
        label = "" if args[3] == "--clear" else args[3]
        ok, _res, err = hc_rpc(
            "terminal.label",
            {"terminal": terminal, "labels": {"herdr_remote.label": label}},
            **rpc_kw,
        )
        clear_cache(remote or "local")
        return _completed(args, 0 if ok else 1, "", err)

    # Desktop window actions (`herdr-app do ...` when an open Herdr Desktop window is present)
    app_kw = {
        "app_bin": app_bin,
        "remote": remote,
        "remote_app_bin": remote_app_bin,
        "ssh_args": ssh_args,
        "remote_lock": remote_lock,
    }
    if (noun, verb) == ("agent", "focus") and len(args) >= 3:
        return _run_herdr_app(["do", "agent.focus", "--terminal", decode_pane_id(args[2])], **app_kw)
    if (noun, verb) == ("tab", "create"):
        ws_id = _parse_flag(args[2:], "--workspace")
        label = _parse_flag(args[2:], "--label")
        cmd_args = ["do", "tab.new"]
        if ws_id and not ws_id.startswith("hc-space:"):
            cmd_args += ["--space", ws_id]
        if label:
            cmd_args += ["--name", label]
        res = _run_herdr_app(cmd_args, **app_kw)
        clear_cache(remote or "local")
        return res
    if (noun, verb) == ("tab", "rename") and len(args) >= 4:
        res = _run_herdr_app(["do", "tab.rename", "--tab", args[2], "--name", args[3]], **app_kw)
        clear_cache(remote or "local")
        return res
    if (noun, verb) == ("tab", "close") and len(args) >= 3:
        res = _run_herdr_app(["do", "tab.close", "--tab", args[2]], **app_kw)
        clear_cache(remote or "local")
        return res

    return _completed(args, 1, "", f"unsupported herdr-core action: {noun} {verb}")


def put_file_via_hc(
    spool_path: str,
    pane_id: str,
    clean_filename: str,
    *,
    hc_bin: str = "hc",
    remote: str | None = None,
    remote_hc_bin: str = "hc",
    ssh_args: tuple[str, ...] | list[str] = (),
    timeout: float = 120.0,
) -> str:
    """Deliver an uploaded file beside a federated `hc` terminal via `hc put --json`."""
    terminal = decode_pane_id(pane_id)
    with tempfile.TemporaryDirectory() as staging:
        staged = os.path.join(staging, clean_filename)
        shutil.copyfile(spool_path, staged)
        if remote:
            raise OSError("SSH remotes use upload_ssh directly")
        proc = subprocess.run(
            [hc_bin, "put", "--json", terminal, staged],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    if proc.returncode != 0:
        raise OSError((proc.stderr or proc.stdout or f"hc put exited {proc.returncode}").strip()[:200])
    data = json.loads(proc.stdout)
    dest = str(data.get("path") or "").strip()
    if not dest:
        raise OSError("hc put returned no destination path")
    os.remove(spool_path)
    return dest
