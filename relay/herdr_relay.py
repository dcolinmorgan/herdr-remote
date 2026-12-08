#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = ["websockets>=14.0", "zeroconf>=0.80.0", "pywebpush>=2.0.0", "py-vapid>=1.9.0"]
# ///
"""herdr-remote relay — polls herdr, accepts push events (HTTP POST + WebSocket + UDP), broadcasts to clients."""
import asyncio, base64, binascii, hashlib, hmac, json, logging, os, re, secrets, shlex, shutil, signal, socket, subprocess, tempfile, threading, time

try:
    from websockets.asyncio.server import serve
except ImportError:
    from websockets.server import serve
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from logging.handlers import RotatingFileHandler
import sys

try:
    from agent_state import complete_agent_update_message
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location

    _agent_state_spec = spec_from_file_location(
        "herdr_remote_agent_state",
        os.path.join(os.path.dirname(__file__), "agent_state.py"),
    )
    _agent_state_module = module_from_spec(_agent_state_spec)
    _agent_state_spec.loader.exec_module(_agent_state_module)
    complete_agent_update_message = _agent_state_module.complete_agent_update_message

try:
    import transcript
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location

    _transcript_spec = spec_from_file_location(
        "herdr_remote_transcript",
        os.path.join(os.path.dirname(__file__), "transcript.py"),
    )
    transcript = module_from_spec(_transcript_spec)
    _transcript_spec.loader.exec_module(transcript)

try:
    import uploads
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location

    _uploads_spec = spec_from_file_location(
        "herdr_remote_uploads",
        os.path.join(os.path.dirname(__file__), "uploads.py"),
    )
    uploads = module_from_spec(_uploads_spec)
    _uploads_spec.loader.exec_module(uploads)

try:
    import hc_backend
except ModuleNotFoundError:
    from importlib.util import module_from_spec, spec_from_file_location

    _hc_spec = spec_from_file_location(
        "herdr_remote_hc_backend",
        os.path.join(os.path.dirname(__file__), "hc_backend.py"),
    )
    hc_backend = module_from_spec(_hc_spec)
    _hc_spec.loader.exec_module(hc_backend)

def _get_log_dir():
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Logs/herdr-remote")
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", os.path.expanduser("~/AppData/Local"))
        return os.path.join(base, "herdr-remote", "logs")
    if os.path.isdir("/var/log") and os.access("/var/log", os.W_OK):
        return "/var/log/herdr-remote"
    return os.path.expanduser("~/.local/state/herdr-remote/log")

LOG_DIR = os.environ.get("HERDR_LOG_DIR", _get_log_dir())
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "relay.log")
AUDIT_FILE = os.path.join(LOG_DIR, "audit.log")

_formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
_file_handler = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3)
_file_handler.setFormatter(_formatter)
_console_handler = logging.StreamHandler()
_console_handler.setFormatter(_formatter)

log = logging.getLogger("herdr-relay")
log.setLevel(logging.INFO)
log.addHandler(_file_handler)
log.addHandler(_console_handler)
logging.getLogger("websockets").setLevel(logging.WARNING)

HERDR = (
    os.environ.get("HERDR_BIN")
    or shutil.which("herdr")
    or ("herdr" if sys.platform == "win32" else "/opt/homebrew/bin/herdr")
)
REMOTE_HERDR = os.environ.get("HERDR_REMOTE_BIN", "herdr")
BACKEND_MODE = (os.environ.get("HERDR_BACKEND", "auto") or "auto").strip().lower()
if BACKEND_MODE not in {"auto", "herdr", "hc"}:
    raise SystemExit(f"Unsupported HERDR_BACKEND {BACKEND_MODE!r}; expected auto, herdr, or hc")
_EXPLICIT_HERDR_BIN = bool(os.environ.get("HERDR_BIN", "").strip())
_EXPLICIT_HC_BIN = bool(os.environ.get("HC_BIN", "").strip())
HC_BIN = (
    os.environ.get("HC_BIN")
    or shutil.which("hc")
    or ("hc" if sys.platform == "win32" else os.path.expanduser("~/.local/bin/hc"))
)
REMOTE_HC_BIN = os.environ.get("HERDR_REMOTE_HC_BIN", "hc")
HERDR_APP_BIN = (
    os.environ.get("HERDR_APP_BIN")
    or shutil.which("herdr-app")
    or ("herdr-app" if sys.platform == "win32" else os.path.expanduser("~/.local/bin/herdr-app"))
)
REMOTE_HERDR_APP_BIN = os.environ.get("HERDR_REMOTE_APP_BIN", "herdr-app")
_host_backend = {}
# Panes with no agent in them. herdr reports 30 panes on this host and only 10 hold an agent, so
# two thirds of the operator's terminals are invisible to every client. Listing and reading them
# costs nothing extra -- they come out of the same `pane list` the poll already runs -- but
# WRITING to one is arbitrary command execution on the host, with no agent-side approval prompt
# in the way. That is a capability the relay did not have, so it arrives behind a switch rather
# than with an upgrade. See SECURITY.md.
SHELL_PANES = os.environ.get("HERDR_SHELL_PANES", "").strip().lower() not in {
    "", "0", "false", "no", "off",
}
# How many neighbour steps focus_shell_pane will take before giving up (see there).
PANE_WALK_LIMIT = 6
WS_PORT = int(os.environ.get("HERDR_RELAY_PORT", "8375"))
RELAY_HOST = os.environ.get("HERDR_RELAY_HOST", "127.0.0.1")
POLL_INTERVAL = 2
# Reading an idle agent pane to see whether it is really sitting on a question herdr's own
# detection missed (see pane_awaiting_answer). Every such read is a herdr call -- an SSH round
# trip on a remote host -- so it is NOT done every tick for every pane. A pane is read when its
# status has just changed (an agent that stops working is exactly when a question appears), when
# it is already known to hold one, and otherwise once every QUESTION_PROBE_INTERVAL ticks as a
# backstop for panes that were already waiting when the relay started. Set HERDR_QUESTION_PROBE=0
# to switch the whole thing off and take herdr's status at face value.
QUESTION_PROBE = os.environ.get("HERDR_QUESTION_PROBE", "").strip().lower() not in {
    "0", "false", "no", "off",
}
QUESTION_PROBE_INTERVAL = max(1, int(os.environ.get("HERDR_QUESTION_PROBE_POLLS", "5") or 5))
# Which herdr statuses can be hiding an unanswered question. `working` cannot -- the agent is
# running -- and `blocked` needs no help, the poll already reads it. Everything else can, and
# `done` is not a curiosity: it is what `pane list` reports for the very pane this was built for.
# herdr has two vocabularies here and they disagree on the same pane at the same moment --
# measured, `pane list` said `done` for w8:p1 while `agent explain` said `idle` -- and it is
# `pane list` the relay ships. Naming the two that are excluded, rather than the ones allowed,
# is what stops a third spelling from silently switching the feature off again.
QUESTION_PROBE_SKIP_STATUSES = frozenset({"working", "blocked"})
AUTH_TOKEN = os.environ.get("HERDR_RELAY_TOKEN", "")  # Optional: shared secret for relay auth
TRUSTED_ORIGINS = [o.strip().lower() for o in os.environ.get("HERDR_TRUSTED_ORIGINS", "").split(",") if o.strip()]

# Session selection per source. Key is None for local, else the "user@host"
# string from HERDR_REMOTES. Value is a session name, or None to follow
# herdr's own default session.
DEFAULT_LOCAL_SESSION = os.environ.get("HERDR_SESSION") or None
ACTIVE_SESSIONS = {}


def active_session_for(remote=None):
    """Session name for one source, or None for herdr's default session."""
    if remote in ACTIVE_SESSIONS:
        return ACTIVE_SESSIONS[remote]
    return DEFAULT_LOCAL_SESSION if remote is None else None


def _herdr_env(session):
    """Child environment targeting one session.

    Returning the inherited environment is wrong for the default session: the
    relay's own env pins HERDR_SESSION via config.env, and HERDR_SOCKET_PATH is
    present whenever the relay runs inside a herdr pane. Both must be removed.
    """
    env = os.environ.copy()
    if session:
        env["HERDR_SESSION"] = session
        env.pop("HERDR_SOCKET_PATH", None)
    else:
        env.pop("HERDR_SESSION", None)
        env.pop("HERDR_SOCKET_PATH", None)
    return env

# VAPID Web Push
VAPID_PUBLIC_KEY = os.environ.get("HERDR_VAPID_PUBLIC", "")
VAPID_PRIVATE_KEY = os.environ.get("HERDR_VAPID_PRIVATE", "")
VAPID_SUBJECT = os.environ.get("HERDR_VAPID_SUBJECT", "mailto:herdr@localhost")
# Apple validates the VAPID `sub` claim and rejects anything that is not a real mailto: address
# or https: URL. "localhost" is not a domain, so the default above earns a blanket 403
# BadJwtToken from web.push.apple.com -- while FCM and Mozilla accept it without comment. Push
# therefore works everywhere EXCEPT iOS, which is the platform most likely to be the reason
# somebody installed the PWA in the first place.
#
# Nothing about the failure is visible from the app: subscribing succeeds, the toggle turns
# green, push_subs.json fills in, and the handset simply never buzzes. Worth saying out loud at
# startup and again on the first 403, because the alternative is guessing.
VAPID_SUBJECT_IS_DEFAULT = "HERDR_VAPID_SUBJECT" not in os.environ
push_subscriptions = []  # list of PushSubscription dicts
PUSH_SUBS_FILE = os.path.join(LOG_DIR, "push_subs.json")
ACTIVE_SESSIONS_FILE = os.path.join(LOG_DIR, "active_sessions.json")


ACTIVITY_FILE = os.path.join(LOG_DIR, "activity.json")
# Entries untouched for this long are dropped on load -- a backstop for panes whose removal we
# missed (an unclean shutdown). `activity_forget` is the real reaper.
ACTIVITY_PRUNE_AFTER = 30 * 24 * 60 * 60
# At most one disk write per this window. An open pane's mirror tick marks it seen every 3s; in
# memory that is free, on disk it would be a write per tick forever. Losing <=10s of "seen"
# precision to a crash is imperceptible in a feature whose finest unit is "just now".
ACTIVITY_FLUSH_DEBOUNCE = 10.0
# Messages that mean a client is looking at or driving a pane, which is what clears its unread
# state. One place, so a new handler cannot forget. `focus` is absent on purpose: it moves herdr's
# own cursor at the desk without the client reading anything, and `seen` is about what YOU looked
# at through the relay. So are the tab/workspace verbs, which name no pane.
SEEN_ON = frozenset({
    "read_pane", "get_history", "respond", "send_keys", "send_text", "agent_prompt",
    "question_toggle", "question_submit", "upload_start",
})

# Files a client uploads to an agent's machine (see relay/uploads.py for the naming rules). This is
# a write power the relay did not have before: a file of the reader's choosing lands on the host,
# and the pane's agent reads it. It is on by default because the files land outside every project,
# in a folder the relay deletes when the conversation ends, and HERDR_UPLOADS=0 turns it off.
UPLOADS_ENABLED = os.environ.get("HERDR_UPLOADS", "").strip().lower() not in {
    "0", "false", "no", "off",
}
UPLOAD_MAX_BYTES = int(os.environ.get("HERDR_UPLOAD_MAX_BYTES", "") or 20 * 1024 * 1024)
UPLOAD_TTL_HOURS = float(os.environ.get("HERDR_UPLOAD_TTL_HOURS", "") or 72)
UPLOAD_ROOT = os.path.expanduser("~/.cache/herdr-remote/uploads")
# Which folders this relay wrote, so the sweep deletes its own and never another relay's.
UPLOAD_LEDGER_FILE = os.path.join(LOG_DIR, "uploads.json")
# Chunks collect here before the file is placed. A remote pane needs a local copy anyway -- the SSH
# call pipes the whole file in one session -- and spooling a local pane too gives both one path.
UPLOAD_SPOOL_DIR = os.path.join(LOG_DIR, "upload-spool")
# An upload that sends no chunk for this long is dropped, so a phone that lost its signal mid-file
# does not leave a spool file behind until the connection itself times out.
UPLOAD_IDLE_SECONDS = 60
# One SSH session carries the whole file. 20 MiB over a slow uplink takes far longer than the 15s a
# herdr call gets, so this has its own ceiling.
UPLOAD_SSH_TIMEOUT = 120
# The sweep's delete and expire scripts move no file, so they get the herdr call's 15s. They run
# inside the poll, and a hung sshd would otherwise hold every client's snapshot for 120s per host.
UPLOAD_SWEEP_SSH_TIMEOUT = 15
# How many files may be placed at once, across every connection. Placing a file runs on asyncio's
# default executor, and the remote branch holds its thread for up to UPLOAD_SSH_TIMEOUT -- the same
# pool the poll, every pane read and every keystroke use. One upload per connection caps a single
# client, but nothing caps connections, so a handful of tabs finishing remote uploads together
# would otherwise stall the relay itself rather than just the uploads.
UPLOAD_STORE_SLOTS = int(os.environ.get("HERDR_UPLOAD_STORE_SLOTS", "") or 2)

if RELAY_HOST not in {"127.0.0.1", "localhost", "::1"} and not AUTH_TOKEN:
    raise SystemExit("HERDR_RELAY_TOKEN is required when HERDR_RELAY_HOST binds beyond loopback")

# Remote hosts: comma-separated SSH targets
REMOTES = [r.strip() for r in os.environ.get("HERDR_REMOTES", "").split(",") if r.strip()]

TOOL_OPTIONS = ["yes, single permission", "trust, always allow", "no (tab to edit)"]
SUBAGENT_OPTIONS = ["approve all pending", "configure individually", "exit (cancel subagents)"]
# Lines read_pane drops as chrome. NOTE: `esc to cancel` here is CASE-SENSITIVE on purpose and
# must stay that way. question_footer_at_bottom looks for that same phrase to tell a live question
# from a picture of one, and it only ever sees what read_pane kept -- claude spells its footer
# `Esc to cancel`, so the two coexist. Adding re.IGNORECASE here would delete the footer on a wide
# pane before the probe could read it, and pane_awaiting_answer would go quiet with nothing to say
# why. (A narrow pane is safe either way: the wrap that defeats herdr's own literal defeats this
# one too.) tests/test_herdr_relay.py pins both halves.
CHROME_RE = re.compile(
    r"^[\s\u2500\u2501\u2550_\u2014\u2502|\u25d4\u25d1\u25d5\u25cf\s]+$"
    r"|Kiro\s[\u00b7\u2022]"
    r"|esc to cancel"
    r"|type to queue"
    r"|^\s*[\u25d4\u25d1\u25d5\u25cf]\s+(Shell|Bash)"
)
QUESTION_OPTION_RE = re.compile(
    r"^(?P<cursor>[\uf054>\u203a\u276f\u25b8\u2192])?\s*"
    r"(?P<marker>[\uf046\uf10c\uf192\uf096\uf14a\u25cb\u25c9\u2610\u2611]|\([ o]\)|\[[ xX]\])\s+"
    r"(?P<label>.+?)\s*$"
)
QUESTION_OTHER = "Other (type your own)"


clients = set()
last_statuses = {}

# --- Pane activity: what moved, and what you have looked at ---
#
# herdr's pane records carry no timestamps at all, so the relay derives and owns both. Two numbers
# per pane are enough for a client to triage a herd:
#   active_at -- the last agent status transition this relay observed
#   seen_at   -- the last time a client opened or drove the pane through this relay
#
# "Unseen" is then a COMPARISON, not a stored flag: an agent is newly-finished-and-unread exactly
# when `status == "done" and active_at > seen_at`. Opening the pane sets seen_at = now and the row
# leaves that section on its own -- nothing to mark read, nothing to keep in sync.
#
# Keyed by (host, pane_id), unlike the maps above: every herdr numbers its own panes, so a bare pane
# id is not unique across the hosts this relay polls, and this is the one such map written to disk,
# where a collision would stick.
pane_activity = {}
# The status this ledger last saw, kept separately from `last_statuses` above -- that one belongs to
# the blocked-push logic and is updated on its own schedule, and two features reading one dict would
# be coupled by call order.
_activity_status = {}
_activity_dirty = False
_activity_flush_task = None
last_blocked_prompts = {}
# (host, pane_id) -> does this idle pane hold a question. Keyed with the host like the activity
# ledger, because every herdr numbers its own panes.
question_panes = {}
question_probe_status = {}
_question_probe_tick = 0
event_queue = asyncio.Queue()
pane_remote_map = {}
# pane_id -> the raw agent_session ref herdr reports (kind id|path + value). Kept server-side
# rather than broadcast: it is the transcript lookup key, and no client needs to know a session
# uuid to ask for that pane's history.
pane_session_map = {}
known_panes = set()
# pane_id -> the record broadcast for a non-agent pane. Separate from agent_cache because the
# handlers need to tell the two apart: a shell pane has no question to detect, no approval to
# match and no `agent focus` to call.
shell_pane_map = {}
agent_cache = {}
# The tab/workspace hierarchy as herdr reports it, refreshed on its own slower cadence (see
# SPACES_POLL_INTERVAL) and immediately after anything that changes it. `(host, id) -> remote`,
# because ids are only unique within one herdr: every host numbers its own workspaces w1, w2, ...
spaces_cache = {"workspaces": [], "tabs": []}
workspace_remote_map = {}
tab_remote_map = {}
_remote_locks = {}
_remote_locks_guard = threading.Lock()
_session_list_cache = {}  # source -> (monotonic_timestamp, sessions_list)
# host label -> did the last `pane list` on that host parse. A failed read and a host with no panes
# both come back from list_panes_from_host as ([], []), and the upload sweep must tell them apart:
# reading "no panes" off a failed SSH call would delete every folder recorded for that host.
pane_list_ok = {}
# host label -> (herdr session, {pane_id: ref_key or None}) for every pane in that host's last good
# `pane list`. The upload sweep's live set, and the ref store_upload names a folder from. Per host
# because a pane id is only unique within one herdr: `w1:p1` exists on every host, and the bare-id
# maps above (known_panes, pane_session_map) would let a pane alive on one host keep -- or a pane
# closed on another delete -- the uploads of its namesake. The session is the one the read was
# made under, not the one active when the sweep runs: a `session_switch` that lands while a read is
# in its worker thread would otherwise judge session B's uploads against session A's panes. A
# failed read, or one a switch overtook, leaves the host's previous pair here.
pane_refs_by_host = {}
# Every folder this relay has written an upload into (see uploads.valid_entry for the shape).
# Appended from a worker thread by store_upload and swept from another by the poll, so every
# change and every save goes through the lock.
upload_ledger = uploads.load_ledger(UPLOAD_LEDGER_FILE)
_upload_ledger_lock = threading.Lock()
# Idle-timeout drops in flight. The loop keeps only a weak reference to a task, so one that is not
# held here can be collected before it has deleted its spool.
_upload_tasks = set()
# Held while a file is placed, so the executor keeps threads for the poll and for keystrokes.
_upload_store_slots = asyncio.Semaphore(UPLOAD_STORE_SLOTS)
# host label -> the (session, live set) the last sweep of that host acted on. The sweep compares against it so
# a remote host costs an SSH call when its panes or refs change, not one per poll.
_upload_swept_refs = {}
# monotonic time of the last TTL run, None until the first poll. The first poll also forces a sweep
# of every host, which is what catches panes that closed while the relay was down.
_upload_expired_at = None
# Whether the first poll has emptied the spool. Its own flag rather than _upload_expired_at, because
# a first poll that a switch overtook claims no hour, and the spool must not be cleared again once
# known_panes is full and an upload can be in flight.
_upload_spool_cleared = False
UPLOAD_EXPIRE_INTERVAL = 3600


WEB_APP_CSP = (
    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
    "font-src 'self'; connect-src 'self' ws: wss: http: https:; "
    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)

SAFE_RESPONSES = {
    "y", "n", "a", "yes", "no", "trust",
    "yes, single permission", "trust, always allow", "no (tab to edit)",
    "approve all pending", "configure individually", "exit (cancel subagents)",
}
# Keys the relay will forward, in the grammar herdr actually validates. Live-verified against
# herdr 0.8.0 (protocol 19) on a throwaway session:
#   accepted -- bare specials (Enter Escape Tab Space Backspace BS Up Down Left Right F1..F12),
#               any single character, `+`-joined chords (ctrl+c, shift+tab, alt+Up), and `C-c`,
#               which is the ONE tmux-style spelling herdr still aliases to interrupt;
#   rejected -- C-u, M-x, BTab, BSpace, PageUp, PageDown, Home, End, Insert, Delete.
# `BSpace` used to sit in this set and could never have worked: herdr answers
# `invalid_key: unsupported key BSpace`. Chords are validated by key_is_allowed(), not enumerated
# here, because the web app composes them at runtime (ctrl+/shift+ any key) -- this set is the
# bare-key half of the grammar, and it must stay a self-contained literal expression
# (tests/test_telegram.py evaluates it straight out of the AST).
SAFE_KEYS = {
    "y", "n", "a",
    "Enter", "Escape", "Tab", "Space", "Backspace", "BS",
    "Up", "Down", "Left", "Right",
    "C-c",
} | {str(number) for number in range(10)} | {f"F{index}" for index in range(1, 13)}

# Modifiers herdr accepts in a chord. `cmd`/`super` are also valid upstream but no client sends
# them, so they stay out: an allowlist should not be wider than the UI that feeds it.
SAFE_MODIFIERS = {"ctrl", "shift", "alt"}

# Special key NAMES, lowercased, because herdr matches them case-insensitively -- `shift+tab` and
# `esc` both ack, so a client spelling them that way is not wrong. Single characters stay
# case-sensitive (they are typed literally), which is why they aren't in here.
SAFE_SPECIAL_KEYS = {
    "enter", "escape", "esc", "tab", "space", "backspace", "bs",
    "up", "down", "left", "right",
} | {f"f{index}" for index in range(1, 13)}


# Keys herdr's own validator refuses in EVERY spelling -- live re-checked on herdr 0.8.2, which
# answers `unsupported key PageUp` to PageUp/PgUp/pageup/PgDn/Page_Up alike, and the same for
# Home and End with or without a modifier. No respelling reaches them through `pane send-keys`.
#
# `pane send-text` is a byte channel and passes ESC through verbatim (probed by running `cat -v`
# in a throwaway pane, which then showed `^[[5~`), so the relay delivers these as the CSI bytes a
# terminal would emit for the key. A real TUI reads them AS the key: `less` on a 500-line file
# paged from row 1 to row 70 on ESC[6~ and back to row 1 on ESC[5~.
#
# Modified forms are computed rather than enumerated -- xterm encodes the modifier as
# 1 + shift(1) + alt(2) + ctrl(4), so ctrl+Home is ESC[1;5H and shift+PageUp is ESC[5;2~.
#
# Insert and Delete are refused by herdr too and would be one line each here; they stay out until
# a client asks for them, so this table only covers keys something actually sends.
CSI_MODIFIER_BITS = {"shift": 1, "alt": 2, "ctrl": 4}
CSI_TILDE_KEYS = {"pageup": "5", "pagedown": "6"}
CSI_LETTER_KEYS = {"home": "H", "end": "F"}


def key_escape_sequence(key):
    """The CSI bytes for a key herdr cannot send, or "" when `pane send-keys` should take it.

    Accepts the same `+`-joined grammar as key_is_allowed, so `PageUp`, `pageup` and `ctrl+Home`
    all resolve. An unknown or repeated modifier resolves to "" and is then refused by
    key_is_allowed, rather than silently going out as the unmodified key.
    """
    if not isinstance(key, str) or not key:
        return ""
    *modifiers, base = key.split("+")
    base = base.lower()
    if base not in CSI_TILDE_KEYS and base not in CSI_LETTER_KEYS:
        return ""
    modifiers = [modifier.lower() for modifier in modifiers]
    if len(set(modifiers)) != len(modifiers):
        return ""
    if not all(modifier in CSI_MODIFIER_BITS for modifier in modifiers):
        return ""
    code = 1 + sum(CSI_MODIFIER_BITS[modifier] for modifier in modifiers)
    if base in CSI_TILDE_KEYS:
        number = CSI_TILDE_KEYS[base]
        return f"\x1b[{number}~" if code == 1 else f"\x1b[{number};{code}~"
    letter = CSI_LETTER_KEYS[base]
    return f"\x1b[{letter}" if code == 1 else f"\x1b[1;{code}{letter}"


def key_is_allowed(key):
    """True when herdr's key validator would accept `key` AND the relay is willing to send it.

    Two shapes pass: a bare key (SAFE_KEYS, or any special name in any case), and a `+`-joined
    chord whose modifiers are all in SAFE_MODIFIERS and whose base is a single printable character
    or a special name -- herdr takes `alt+Up`, `shift+tab` and `ctrl+c` alike.

    Bare single characters stay limited to SAFE_KEYS (y/n/a/digits) even though herdr would type
    any of them: send_keys is for control, and free text has its own gated channels.

    A repeated modifier (`ctrl+ctrl+c`) is refused HERE regardless of what herdr does with it --
    it only ever arrives from a client bug, and forwarding a malformed chord into a live terminal
    is not the way to find that out.
    """
    if not isinstance(key, str) or not key:
        return False
    if key in SAFE_KEYS or key.lower() in SAFE_SPECIAL_KEYS:
        return True
    if key_escape_sequence(key):
        return True
    if "+" not in key:
        return False
    *modifiers, base = key.split("+")
    if not modifiers or not base:
        return False
    modifiers = [modifier.lower() for modifier in modifiers]
    if not all(modifier in SAFE_MODIFIERS for modifier in modifiers):
        return False
    if len(set(modifiers)) != len(modifiers):
        return False
    if base.lower() in SAFE_SPECIAL_KEYS:
        return True
    return len(base) == 1 and base.isprintable()


# --- Id allowlist ---
# Ids come from herdr and look like `w0:p1`, `pane-7`, `gone:pane`. Anything outside this set
# cannot be a real id, and is the shape a payload needs to break out of a quote or a tag in a
# client that interpolates it.
#
# fullmatch, never `...$`: python's `$` also matches BEFORE a trailing newline, so `w1:p1\n`
# would pass -- and a newline inside an id is an unterminated string literal in every client
# that builds a handler out of one.
ID_PATTERN = re.compile(r"[A-Za-z0-9:_.-]{1,128}")


def valid_id(value):
    return bool(value) and ID_PATTERN.fullmatch(str(value)) is not None


# Values already refused, so the warning below is one line per offending id rather than one per
# poll tick -- every ingest path this guards runs on a timer or an unauthenticated socket, and a
# single bad pane would otherwise fill the log at POLL_INTERVAL forever. Bounded because the UDP
# path takes datagrams from anything on this host: past the cap the ledger is emptied and the
# next sighting of a value logs again, which costs a repeated line and never unbounded memory.
REFUSED_ID_MEMORY = 512
_refused_ids = set()


def accept_id(field, value):
    """True when `value` is an id the relay will pass on; otherwise False, logged once.

    The refusal is never a rewrite. A sanitised id would still name a pane -- a DIFFERENT pane --
    so every caller drops the record (or blanks the grouping field) instead of repairing it.
    """
    if valid_id(value):
        return True
    key = (field, str(value)[:160])
    if key not in _refused_ids:
        if len(_refused_ids) >= REFUSED_ID_MEMORY:
            _refused_ids.clear()
        _refused_ids.add(key)
        log.warning("refusing %s %r: not a herdr id", field, str(value)[:160])
    return False


def grouping_id(field, value):
    """A workspace/tab id, or "" when it is not one herdr could have produced.

    Blanked rather than dropping the pane that carries it: a pane missing from the list is a pane
    the reader cannot answer, while a pane missing its chip is still fully usable.
    """
    if not value:
        return ""
    return value if accept_id(field, value) else ""


# Every id a pushed event may carry. `agent_event` is validated at each producer (UDP, HTTP `?d=`,
# WebSocket) AND again when event_push dequeues it, because the queue is the one place all three
# meet and nothing downstream of it looks at an id twice.
EVENT_ID_FIELDS = ("pane_id", "workspace_id", "tab_id")


def event_ids_are_safe(event):
    """True when every id present on a pushed event is one herdr could have produced.

    An absent or empty field passes: event_push already does nothing with an event that names no
    pane. Anything PRESENT is held to the charset, since this is the last gate before the value
    is cached under agent_cache and broadcast.
    """
    if not isinstance(event, dict):
        return False
    return all(not event.get(field) or accept_id(field, event[field]) for field in EVENT_ID_FIELDS)


# --- Audit logging ---
_audit_handler = RotatingFileHandler(AUDIT_FILE, maxBytes=5 * 1024 * 1024, backupCount=3)
_audit_handler.setFormatter(logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%dT%H:%M:%S"))
audit_log = logging.getLogger("herdr-audit")
audit_log.setLevel(logging.INFO)
audit_log.addHandler(_audit_handler)
audit_log.propagate = False


# --- WebSocket Origin Validation (CVE mitigation) ---
# Prevents drive-by attacks from malicious webpages when relay runs without token

def relay_host_is_loopback(host: str) -> bool:
    """Check if host is a loopback address."""
    if not host:
        return False
    host = host.lower()
    return host in {"127.0.0.1", "localhost", "::1", "[::1]"}

def normalized_origin(parsed) -> str:
    """Normalize origin to scheme://host:port for comparison."""
    scheme = (parsed.scheme or "http").lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    # Default ports
    if port is None:
        port = 443 if scheme == "https" else 80
    return f"{scheme}://{host}:{port}"

def trusted_websocket_origin(origin: str) -> bool:
    """
    Check if a WebSocket Origin header should be trusted.
    
    - No Origin (native clients like Telegram bot, macOS app): allowed
    - Token authentication enabled: origin check skipped (token governs access)
    - Origin 'null': rejected (opaque origins, sandboxed iframes)
    - Non-HTTP schemes: allowed (file://, app://, etc. are local)
    - Explicitly trusted origins (HERDR_TRUSTED_ORIGINS): allowed
    - Loopback origins (localhost, 127.0.0.1): allowed on loopback relay
    - Everything else: rejected
    """
    import urllib.parse as urlparse
    
    # Native clients don't send Origin
    if not origin:
        return True
    
    # Token auth takes precedence
    if AUTH_TOKEN:
        return True
    
    # Opaque origin (sandboxed iframe, etc.) - reject
    if origin.lower() == "null":
        return False
    
    try:
        parsed = urlparse.urlsplit(origin)
    except Exception:
        return False
    
    scheme = (parsed.scheme or "").lower()
    
    # Non-HTTP schemes (file://, app://, etc.) are local apps
    if scheme not in {"http", "https"}:
        return True
    
    # Check explicit trusted origins
    if TRUSTED_ORIGINS:
        norm = normalized_origin(parsed)
        if norm in TRUSTED_ORIGINS or origin.lower() in TRUSTED_ORIGINS:
            return True
    
    # On loopback relay, allow loopback origins
    if relay_host_is_loopback(RELAY_HOST):
        return relay_host_is_loopback(parsed.hostname)
    
    return False


def audit(action: str, ip: str, device: str, pane_id: str, detail: str = ""):
    """Append a write action to the audit log as structured JSONL."""
    import datetime
    entry = {
        # Same wire format as before -- `Z`, not `+00:00` -- now that utcnow() is deprecated
        # and warned once per audit() per process into the journal.
        "ts": datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z"),
        "action": action,
        "paneId": pane_id,
        "ip": ip,
        "device": device,
    }
    if detail:
        entry["detail"] = detail[:120]  # truncate like collie
    audit_log.info(json.dumps(entry, separators=(",", ":")))


# --- Web Push helpers ---
def _load_push_subs():
    global push_subscriptions
    if os.path.isfile(PUSH_SUBS_FILE):
        try:
            with open(PUSH_SUBS_FILE) as f:
                push_subscriptions = json.load(f)
        except Exception:
            push_subscriptions = []


def _save_push_subs():
    with open(PUSH_SUBS_FILE, "w") as f:
        json.dump(push_subscriptions, f)


def _load_active_sessions():
    """Restore session selection. Mirrors _load_push_subs: never raises.

    Values are restricted to str or None: a hand-edited or corrupted entry
    like {"local": 5} would otherwise land in ACTIVE_SESSIONS[None] as-is,
    then _herdr_env(5) sets env["HERDR_SESSION"] = 5 and
    subprocess.run(env=...) raises TypeError -- which run_herdr swallows,
    so the relay silently reports zero agents forever, surviving every
    restart. This is also the one place a persisted value reaches
    _invoke_herdr's remote branch (which interpolates it straight into the
    ssh argv) without ever passing through apply_session_switch's
    get_sessions() allowlist, so gating the type on load is the load-time
    half of keeping that argv interpolation sane.
    """
    if not os.path.isfile(ACTIVE_SESSIONS_FILE):
        return
    try:
        with open(ACTIVE_SESSIONS_FILE) as f:
            stored = json.load(f)
        if not isinstance(stored, dict):
            return
    except Exception:
        return
    for key, value in stored.items():
        if value is not None and not isinstance(value, str):
            continue
        ACTIVE_SESSIONS[None if key == "local" else key] = value


# --- Pane activity ledger ---
def _load_activity():
    """Read the ledger, dropping anything malformed and anything past the prune horizon.

    Every field is checked because this file outlives the process that wrote it: a shape change, a
    truncated write or a hand-edit must cost the unread column, not the relay's startup.
    """
    global pane_activity
    if not os.path.isfile(ACTIVITY_FILE):
        return
    try:
        with open(ACTIVITY_FILE) as f:
            raw = json.load(f)
    except Exception as e:
        log.warning("could not read %s: %s", ACTIVITY_FILE, e)
        return
    if not isinstance(raw, dict):
        return
    now = time.time()
    loaded = {}
    for host, panes in raw.items():
        if not isinstance(host, str) or not isinstance(panes, dict):
            continue
        for pane_id, entry in panes.items():
            if not isinstance(pane_id, str) or not isinstance(entry, dict):
                continue
            active, seen = entry.get("active_at"), entry.get("seen_at")
            # bool is an int in python, and `True` as a timestamp would sort every pane unread.
            if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in (active, seen)):
                continue
            if now - max(active, seen) > ACTIVITY_PRUNE_AFTER:
                continue
            loaded[(host, pane_id)] = {"active_at": float(active), "seen_at": float(seen)}
    pane_activity = loaded


def _write_activity():
    """BLOCKING. Temp file plus rename, so a crash mid-write cannot leave a half file behind that
    then fails to parse and silently costs everyone's unread state."""
    payload = {}
    for (host, pane_id), entry in pane_activity.items():
        payload.setdefault(host, {})[pane_id] = entry
    tmp = ACTIVITY_FILE + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(payload, f)
        os.replace(tmp, ACTIVITY_FILE)
    except Exception as e:
        log.warning("could not persist %s: %s", ACTIVITY_FILE, e)


async def flush_activity():
    """Write now if anything changed. Called on shutdown; otherwise the debounce drives it."""
    global _activity_dirty
    if not _activity_dirty:
        return
    _activity_dirty = False
    await asyncio.to_thread(_write_activity)


async def _activity_flush_later():
    await asyncio.sleep(ACTIVITY_FLUSH_DEBOUNCE)
    await flush_activity()


def _activity_mark_dirty():
    global _activity_dirty, _activity_flush_task
    _activity_dirty = True
    if _activity_flush_task is not None and not _activity_flush_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop yet, or none any more -- flush_activity() still writes when asked
    _activity_flush_task = loop.create_task(_activity_flush_later())


def pane_host(pane_id):
    """The host label a pane belongs to, from what the poll already recorded. The ledger's key half."""
    return pane_remote_map.get(pane_id) or "local"


def activity_ensure(host, pane_id):
    """First sighting: seed active_at = seen_at = now, so the pane starts out exactly `seen`.

    A client must never open on a screen full of unread alerts, so only transitions observed AFTER
    the relay first saw a pane may mark it unread -- the same rule the blocked-push path already
    applies by never firing on a first sighting.
    """
    if (host, pane_id) in pane_activity:
        return
    now = time.time()
    pane_activity[(host, pane_id)] = {"active_at": now, "seen_at": now}
    _activity_mark_dirty()


def activity_note_active(host, pane_id):
    """The agent moved. The only thing that can make a pane unread."""
    held = pane_activity.get((host, pane_id))
    now = time.time()
    pane_activity[(host, pane_id)] = {
        "active_at": now, "seen_at": held["seen_at"] if held else now,
    }
    _activity_mark_dirty()


def activity_note_seen(pane_id):
    """A client opened or drove this pane. Clears its unread state by construction.

    Unknown panes are ignored rather than seeded: a client naming a pane the relay has never listed
    would otherwise grow the file by one entry per bogus id.
    """
    if not pane_id or pane_id not in known_panes:
        return
    key = (pane_host(pane_id), pane_id)
    held = pane_activity.get(key)
    now = time.time()
    pane_activity[key] = {"active_at": held["active_at"] if held else now, "seen_at": now}
    _activity_mark_dirty()


def activity_forget(host, pane_id):
    """The pane is gone. Drop it so a reused pane id cannot inherit a dead pane's history."""
    _activity_status.pop((host, pane_id), None)
    if pane_activity.pop((host, pane_id), None) is not None:
        _activity_mark_dirty()


def activity_note_statuses(agents):
    """Bump active_at wherever a status changed since this ledger last looked."""
    for agent in agents:
        key = (agent.get("host", "local"), agent["pane_id"])
        status = agent.get("status")
        if key in _activity_status and _activity_status[key] != status:
            activity_note_active(*key)
        _activity_status[key] = status


def stamp_activity(records):
    """Put the two timestamps on records about to go out, in MILLISECONDS -- every client that will
    compare them is JavaScript, and a client should not have to know which unit this relay thinks in.
    A pane with no entry carries neither key, and `isUnseen` is false for both absent."""
    for record in records:
        entry = pane_activity.get((record.get("host", "local"), record["pane_id"]))
        if entry:
            record["last_active_at"] = int(entry["active_at"] * 1000)
            record["last_seen_at"] = int(entry["seen_at"] * 1000)



def _save_active_sessions():
    payload = {("local" if k is None else k): v for k, v in ACTIVE_SESSIONS.items()}
    with open(ACTIVE_SESSIONS_FILE, "w") as f:
        json.dump(payload, f)


def _deliver_push(payload, headers):
    """POST one payload to every subscription. BLOCKING -- pywebpush is requests underneath.

    Works off a snapshot of push_subscriptions and drops dead ones BY VALUE: this runs on a
    worker thread now, so a push_subscribe arriving mid-flight would invalidate any index
    computed before it and pop somebody else's subscription.
    """
    try:
        from pywebpush import webpush
    except ImportError:
        log.warning("pywebpush not installed, skipping push")
        return
    dead = []
    sent = 0
    for sub in list(push_subscriptions):
        try:
            webpush(
                subscription_info=sub,
                data=payload,
                vapid_private_key=VAPID_PRIVATE_KEY,
                vapid_claims={"sub": VAPID_SUBJECT},
                headers=headers,
            )
            sent += 1
        except Exception as e:
            log.warning("Push failed for %.60s: %s", (sub or {}).get("endpoint", "?"), e)
            if "403" in str(e) and VAPID_SUBJECT_IS_DEFAULT:
                log.warning(
                    "  hint: HERDR_VAPID_SUBJECT is unset and Apple rejects the default %r. "
                    "This is the usual cause of a 403 on an apple.com endpoint.",
                    VAPID_SUBJECT,
                )
            # 404/410 is the push service saying this subscription is retired, not a transient
            # failure -- anything else keeps its subscription for the next notification.
            if "410" in str(e) or "404" in str(e):
                dead.append(sub)
    for sub in dead:
        try:
            push_subscriptions.remove(sub)
        except ValueError:
            pass
    if dead:
        _save_push_subs()
    # Only failures were logged, which makes "my phone never buzzed" unfalsifiable from the
    # server side: a push that was never ATTEMPTED and one the push service accepted and the
    # handset then declined to show leave behind exactly the same thing -- nothing. One line per
    # delivery separates those two cases, and it is the only way to tell a relay-side bug from an
    # OS-side one without a Mac and a cable.
    if sent:
        log.info("Push delivered to %d subscription(s)", sent)


async def send_web_push(title: str, body: str, url: str = "/", clear: bool = False):
    """Send push notification to all registered subscriptions.

    Uses collapse topic + TTL so offline devices get only the latest.
    If clear=True, sends a clear instruction instead of showing a notification.
    """
    if not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY:
        return
    if clear:
        payload = json.dumps({"type": "clear", "tag": "herdr-blocked"})
    else:
        payload = json.dumps({"title": title, "body": body, "url": url})
    headers = {"Topic": "herdr-herd", "TTL": "21600"}  # 6h TTL, collapse key
    await asyncio.to_thread(_deliver_push, payload, headers)

_load_push_subs()
_load_active_sessions()
_load_activity()


def _ssh_base_args():
    """SSH options every remote invocation shares, with connection reuse where it is available.

    The poll loop dials every configured host once per POLL_INTERVAL, and each dial used to be a
    full TCP + auth handshake -- 30 handshakes a minute per host at a 2s interval. ControlMaster
    keeps one connection alive across ticks instead. `%C` hashes user/host/port into a
    fixed-width name so the control socket path stays inside the ~104-byte AF_UNIX limit; if the
    path would still be too long, or we are on Windows (whose OpenSSH has no multiplexing), we
    simply run without it rather than break every remote read.
    """
    base = ["-o", "ConnectTimeout=5", "-o", "BatchMode=yes"]
    if sys.platform == "win32":
        return base
    control_path = os.environ.get("HERDR_SSH_CONTROL_PATH") or os.path.join(LOG_DIR, "ssh-%C")
    if len(control_path) > 90:
        log.warning("SSH control path too long (%d chars); running without multiplexing", len(control_path))
        return base
    return base + [
        "-o", "ControlMaster=auto",
        "-o", f"ControlPath={control_path}",
        "-o", "ControlPersist=60s",
    ]


SSH_BASE_ARGS = _ssh_base_args()


def _remote_lock(remote):
    """One lock per SSH target, so concurrent readers queue instead of racing the connection."""
    with _remote_locks_guard:
        remote_lock = _remote_locks.get(remote)
        if remote_lock is None:
            remote_lock = threading.Lock()
            _remote_locks[remote] = remote_lock
        return remote_lock


def _invoke_classic_herdr(*args, remote=None):
    session = active_session_for(remote)
    if remote:
        cmd = ["ssh", *SSH_BASE_ARGS, remote]
        if session:
            # An env= would not survive ssh; the remote shell applies this.
            cmd.append(f"HERDR_SESSION={shlex.quote(session)}")
        cmd += [REMOTE_HERDR, *(shlex.quote(str(arg)) for arg in args)]
        try:
            with _remote_lock(remote):
                return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        except FileNotFoundError:
            return subprocess.CompletedProcess(args=cmd, returncode=127, stdout="", stderr="ssh not found")

    cmd = [HERDR, *args]
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=15, env=_herdr_env(session),
        )
    except FileNotFoundError:
        return subprocess.CompletedProcess(args=cmd, returncode=127, stdout="", stderr="herdr not found")


def _invoke_hc(*args, remote=None):
    return hc_backend.invoke_as_herdr(
        *args,
        hc_bin=HC_BIN,
        remote=remote,
        remote_hc_bin=REMOTE_HC_BIN,
        app_bin=HERDR_APP_BIN,
        remote_app_bin=REMOTE_HERDR_APP_BIN,
        ssh_args=SSH_BASE_ARGS,
        remote_lock=_remote_lock(remote) if remote else None,
    )


def _herdr_pane_list_answered(proc):
    if getattr(proc, "returncode", 1) != 0:
        return False
    raw = (getattr(proc, "stdout", "") or "").strip()
    if not raw:
        return True
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return isinstance(data, dict) and "error" not in data


def _invoke_herdr(*args, remote=None):
    """Run one herdr (or herdr-core `hc`) command, locally or over SSH. BLOCKING -- never call from loop.

    Every call is a subprocess. Locally that is a few ms, but a read reaching past the viewport
    costs seconds and an SSH call can run to the timeout, so everything reachable from async code
    goes through asyncio.to_thread.
    """
    host_key = remote or "local"
    if BACKEND_MODE == "hc":
        _host_backend[host_key] = "hc"
        return _invoke_hc(*args, remote=remote)
    if BACKEND_MODE == "herdr":
        _host_backend[host_key] = "herdr"
        return _invoke_classic_herdr(*args, remote=remote)

    allow_hc_fallback = (remote is not None) or (not _EXPLICIT_HERDR_BIN) or _EXPLICIT_HC_BIN
    if args[:2] == ("pane", "list"):
        if allow_hc_fallback and _host_backend.get(host_key) == "hc":
            hc_res = _invoke_hc(*args, remote=remote)
            if hc_res.returncode == 0:
                return hc_res
        classic = _invoke_classic_herdr(*args, remote=remote)
        if _herdr_pane_list_answered(classic):
            _host_backend[host_key] = "herdr"
            return classic
        if allow_hc_fallback:
            hc_res = _invoke_hc(*args, remote=remote)
            if hc_res.returncode == 0:
                if _host_backend.get(host_key) != "hc":
                    log.info("Detected herdr-core (hc) backend on %s", host_key)
                _host_backend[host_key] = "hc"
                return hc_res
        return classic

    if _host_backend.get(host_key) == "hc":
        return _invoke_hc(*args, remote=remote)
    return _invoke_classic_herdr(*args, remote=remote)


def transcript_ssh(remote, script, ssh_args=()):
    """Run a transcript probe on a remote host, behind the same per-host lock as everything else.

    Bytes, not text: the reply is a framed header plus a raw tail of the transcript, and the cut
    has to be made on a byte boundary before anything tries to decode it.
    """
    cmd = ["ssh", *ssh_args, remote, "sh -c " + shlex.quote(script)]
    with _remote_lock(remote):
        proc = subprocess.run(cmd, capture_output=True, timeout=transcript.REMOTE_TIMEOUT)
    if proc.returncode != 0:
        log.warning("transcript ssh on %s exited %s: %s", remote, proc.returncode,
                    proc.stderr.decode("utf-8", "replace").strip()[:200])
    return proc.returncode, proc.stdout


def upload_ssh(remote, script, stdin_path, timeout=UPLOAD_SSH_TIMEOUT):
    """Run an upload script on a remote host with a local file as its stdin. BLOCKING.

    Unlike transcript_ssh this does NOT take _remote_lock. ControlMaster carries this session
    beside the poll's on the one connection, and a 20 MiB transfer on a slow link held under the
    lock would stall that host's polls -- and every read a client asks for -- for as long as it
    runs. The script never calls herdr, so there is nothing for the lock to protect it from.
    """
    cmd = ["ssh", *SSH_BASE_ARGS, remote, "sh -c " + shlex.quote(script)]
    with open(stdin_path, "rb") as source:
        proc = subprocess.run(cmd, stdin=source, capture_output=True, timeout=timeout)
    if proc.returncode != 0:
        log.warning("upload ssh on %s exited %s: %s", remote, proc.returncode,
                    proc.stderr.decode("utf-8", "replace").strip()[:200])
    return proc.returncode, proc.stdout


def store_upload(spool_path, pane_id, name):
    """Put a finished spool file where the pane's agent can read it, and record the folder. BLOCKING.

    Returns the absolute path on the agent's machine. The folder follows the pane's agent session
    rather than its id (see uploads.folder_for), and the ledger entry keeps the herdr session this
    relay polls for that host, so a sweep after a `session_switch` cannot mistake another session's
    panes for ended ones. Raises OSError when the remote write fails.

    The ref and the session come from pane_refs_by_host, the read the sweep compares against, so
    the folder's name, the ledger's `ref` and its `session` all describe one `pane list`.
    """
    remote = pane_remote_map.get(pane_id)
    session, refs = pane_refs_by_host.get(pane_host(pane_id), (active_session_for(remote), {}))
    ref = refs.get(pane_id)
    folder = uploads.folder_for_key(pane_id, ref)
    name = uploads.stored_name(uploads.clean_name(name), secrets.token_hex(4))
    if remote:
        code, out = upload_ssh(remote, uploads.remote_write_script(folder, name), spool_path)
        lines = out.decode("utf-8", "replace").strip().splitlines()
        if code != 0 or not lines:
            raise OSError(f"upload to {remote} exited {code}")
        path = lines[-1]
        os.remove(spool_path)
    elif _host_backend.get("local") == "hc" and hc_backend.is_federated_pane_id(pane_id):
        path = hc_backend.put_file_via_hc(spool_path, pane_id, name, hc_bin=HC_BIN)
    else:
        path = uploads.place_local(spool_path, UPLOAD_ROOT, folder, name)
    entry = {
        "host": remote or "local",
        "remote": remote,
        "session": session,
        "pane_id": pane_id,
        "folder": folder,
        "ref": ref,
        "path": path,
        "at": time.time(),
    }
    with _upload_ledger_lock:
        upload_ledger.append(entry)
        uploads.save_ledger(UPLOAD_LEDGER_FILE, list(upload_ledger))
    return path


def live_upload_refs(host):
    """Pane id -> ref_key for every pane in `host`'s last good `pane list`. A copy, since the poll
    replaces the map from another thread while a sweep reads it."""
    return dict(pane_refs_by_host.get(host, (None, {}))[1])


def _remote_upload_script(remote, script):
    """Run a sweep script on a remote host. BLOCKING. True when it ran clean.

    Failures are logged rather than raised: the sweep runs inside the poll, and an unreachable host
    must cost its uploads a later retry, not the snapshot every client is waiting for.
    """
    try:
        code, _ = upload_ssh(remote, script, os.devnull, timeout=UPLOAD_SWEEP_SSH_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("upload sweep on %s failed: %s", remote, exc)
        return False
    return code == 0


def _sweep_host(host, session, live):
    """Rule 1 for one host: delete the folders of entries whose conversation ended. BLOCKING.

    The lock is held only to read and to rewrite the ledger, never across the delete, which on a
    remote host is an SSH call. An entry store_upload appends in between is untouched, because the
    rewrite drops the ended entries by identity rather than replacing the list with a stale copy.
    """
    remote = None if host == "local" else host
    with _upload_ledger_lock:
        ended = uploads.ended_entries(upload_ledger, host, session, live)
        ended_ids = {id(entry) for entry in ended}
        # Folders are per host, not per herdr session: two sessions' `w1:p1` with no ref share one.
        still_used = {entry["folder"] for entry in upload_ledger
                      if entry["host"] == host and id(entry) not in ended_ids}
    if not ended:
        return
    folders = sorted({entry["folder"] for entry in ended} - still_used)
    if folders and remote:
        if not _remote_upload_script(remote, uploads.remote_delete_script(folders)):
            return  # the entries stay, so the next forced or changed sweep tries again
    elif folders:
        uploads.delete_local_folders(UPLOAD_ROOT, folders)
    with _upload_ledger_lock:
        upload_ledger[:] = [entry for entry in upload_ledger if id(entry) not in ended_ids]
        uploads.save_ledger(UPLOAD_LEDGER_FILE, list(upload_ledger))


def sweep_ended_uploads(force=False):
    """Rule 1 of the upload sweep, for every host whose last `pane list` read clean. BLOCKING.

    A host whose read failed is skipped outright: its live set would be empty or stale, and an
    empty one reads as "every pane closed". A host is swept again only when its live set changed,
    or when `force` is set (the first poll and then hourly), which keeps a remote host to a few SSH
    calls an hour rather than one per poll.
    """
    for host, ok in list(pane_list_ok.items()):
        if ok is not True:
            continue
        read = pane_refs_by_host.get(host)
        if read is None:
            continue
        session, live = read[0], dict(read[1])
        if not force and _upload_swept_refs.get(host) == (session, live):
            continue
        # Recorded before the attempt, so a host that keeps failing retries on the next change or
        # the hourly force rather than on every poll.
        _upload_swept_refs[host] = (session, live)
        try:
            _sweep_host(host, session, live)
        except (OSError, ValueError) as exc:
            log.warning("upload sweep on %s failed: %s", host, exc)


def clear_upload_spool():
    """Delete every spool file. BLOCKING. Run once, before the first poll registers any pane.

    Uploads are gated on known_panes, which only the poll fills, so before the first poll nothing
    can be in flight and whatever sits in the spool is left from a relay that stopped mid-file.
    """
    try:
        names = os.listdir(UPLOAD_SPOOL_DIR)
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("upload spool unreadable: %s", exc)
        return
    for name in names:
        try:
            os.unlink(os.path.join(UPLOAD_SPOOL_DIR, name))
        except OSError as exc:
            log.warning("upload spool file %s not removed: %s", name, exc)


def expire_uploads():
    """Rule 2 of the upload sweep: the TTL, on this host and every remote. BLOCKING.

    Files past the TTL go first, then empty folders, then the ledger entries past the TTL and the
    local ones whose folder is gone. A remote entry is not checked for its folder, since that would
    cost an SSH call per entry. The TTL alone retires it.

    A remote host runs the script only when its last `pane list` read clean. One that failed is
    likely unreachable, and each try would cost the poll the whole SSH timeout.
    """
    now = time.time()
    ttl_seconds = UPLOAD_TTL_HOURS * 3600
    try:
        uploads.expire_local(UPLOAD_ROOT, ttl_seconds, now)
    except OSError as exc:
        log.warning("upload expiry on this host failed: %s", exc)
    script = uploads.remote_expire_script(UPLOAD_TTL_HOURS * 60)
    for remote in REMOTES:
        if pane_list_ok.get(remote) is not True:
            continue
        if not _remote_upload_script(remote, script):
            log.warning("upload expiry on %s did not run clean", remote)
    cutoff = now - ttl_seconds

    def keep(entry):
        if entry["at"] < cutoff:
            return False
        return entry["host"] != "local" or os.path.isdir(os.path.join(UPLOAD_ROOT, entry["folder"]))

    with _upload_ledger_lock:
        kept = [entry for entry in upload_ledger if keep(entry)]
        if len(kept) == len(upload_ledger):
            return
        upload_ledger[:] = kept
        try:
            uploads.save_ledger(UPLOAD_LEDGER_FILE, list(upload_ledger))
        except OSError as exc:
            log.warning("upload ledger not saved: %s", exc)


def upload_advert():
    """The field an `agents` message carries so a client knows it may offer uploads, and how big.

    Absent rather than zero when uploads are off: the web app shows its button on the field's
    presence, and older clients never look for it at all.
    """
    return {"upload_max_bytes": UPLOAD_MAX_BYTES} if UPLOADS_ENABLED else {}


def run_herdr_result(*args, remote=None):
    return _invoke_herdr(*args, remote=remote)


def run_herdr(*args, remote=None):
    try:
        return _invoke_herdr(*args, remote=remote).stdout.strip()
    except Exception:
        return ""


def _mutate_herdr(*args, remote=None):
    try:
        return run_herdr_result(*args, remote=remote).returncode == 0
    except Exception:
        return False


def get_workspace_labels(remote=None):
    """Map workspace_id to the workspace name the user chose in herdr."""
    raw = run_herdr("workspace", "list", remote=remote)
    try:
        data = json.loads(raw)
        workspaces = data.get("result", {}).get("workspaces", [])
        return {
            w["workspace_id"]: w.get("label", "")
            for w in workspaces
            if w.get("workspace_id") and w.get("label")
        }
    except (json.JSONDecodeError, KeyError):
        return {}


def get_agent_names(remote=None):
    """Map pane_id to the agent's own name in herdr ("mfc-exec", "dre-rev-1").

    This is a second CLI call on a hot path, which the module otherwise avoids -- but the name
    lives nowhere else. `pane list` carries the harness kind (`agent: "claude"`) and the pane's
    own label, never the agent's name, so an agent started as `mfc-exec` reaches every client as
    an empty label and is rendered as `w5:pH`.

    It also makes `rename_agent` mean something. That handler shells out to `herdr agent rename`,
    which sets exactly this field -- so before this map existed, renaming from the app wrote a
    name that no client could ever read back.

    Shaped like get_workspace_labels() and called on the same condition (only when there are
    panes), so an idle host adds no round trips.
    """
    raw = run_herdr("agent", "list", remote=remote)
    try:
        data = json.loads(raw)
        agents = data.get("result", {}).get("agents", [])
        return {
            a["pane_id"]: a["name"]
            for a in agents
            if a.get("pane_id") and a.get("name")
        }
    except (json.JSONDecodeError, KeyError):
        return {}


def activity_title(title, agent):
    """The terminal title, but only when it carries something the cwd does not.

    herdr passes the pane's terminal title straight through, and a claude that is working sets it
    to what it is doing ("fix P0, draft the P1 plan"). Idle and done panes are the problem: of the
    nine agent panes on the host this was measured on, seven reported no title at all and two
    reported the plain banner "Claude Code" -- which is the harness's name, already in the `agent`
    field right beside it, and worth less than the cwd a client would drop to show it. Match the
    banner by prefix so codex and opencode get the same treatment without a per-harness list, and
    so a title that merely mentions the harness ("Claude Code: fix the poll") survives.
    """
    title = (title or "").strip()
    if not title:
        return ""
    flattened = re.sub(r"[^a-z0-9]", "", title.lower())
    if agent and flattened.startswith(re.sub(r"[^a-z0-9]", "", agent.lower())):
        return ""
    return title


def pane_harness(pane):
    """The harness name `pane list` reports, from whichever field this herdr fills.

    `agent` is herdr's `effective_agent_label()`: the hook's label, else the process it
    detected, and the key is omitted when that is None. A session-only integration still
    stores its label on `agent_session.agent` (the persisted session, or the hook's
    session). That is the payload herdr 0.9.3+ returns for a pane screen detection did
    not name -- no top-level `agent`, often `agent_status: "unknown"`, the harness only
    inside the session. The top-level key wins when both are set, so a stale session
    cannot rename a harness herdr actually detected.
    """
    agent = pane.get("agent")
    if agent:
        return agent
    session = pane.get("agent_session")
    if isinstance(session, dict) and session.get("agent"):
        return session["agent"]
    return ""


def pane_session_ref(pane):
    """The agent-session ref herdr reports for a pane, or None when it can't be trusted.

    herdr keeps reporting the LAST session a pane announced, so relaunching a pane under a
    different harness leaves the previous one's ref behind (a pane running pi still advertising a
    claude uuid). The ref carries its own `agent` name, so compare it against the harness herdr
    detected on the pane before believing it. Two omissions stay permissive: a session that
    names no harness (older herdr left that field off), and a pane whose top-level `agent` key
    is absent -- there the session's name is the only one, and it is the name `pane_harness`
    already trusted enough to call the pane an agent.
    """
    session = pane.get("agent_session")
    if not isinstance(session, dict):
        return None
    if session.get("kind") not in {"id", "path"} or not session.get("value"):
        return None
    reported = session.get("agent")
    detected = pane.get("agent")
    if reported and detected and reported != detected:
        return None
    return session


def shell_pane_record(pane, host_label, remote, order=0):
    """The payload for a pane with no agent in it.

    Deliberately NOT an `agents` entry. Six clients render that array and every one of them
    assumes its entries are agents; a shell pane would show up in all of them as a card with an
    empty harness name. It also has none of what an agent entry carries -- herdr reports
    `agent_status: "unknown"` for all 20 of them here, there is no session and no terminal title
    field at all. What it has is a cwd, a place in the hierarchy, and one thing an agent pane
    never has: a real scrollback ring.
    """
    scroll = pane.get("scroll") or {}
    return {
        "pane_id": pane["pane_id"],
        # herdr allows a label on any pane but nothing sets one by default -- all 20 here report
        # null, so clients fall back to project/pane_id and `rename_agent` is the way to fix that.
        "label": pane.get("label") or "",
        "cwd": pane.get("cwd", ""),
        "project": os.path.basename(pane.get("cwd", "")),
        "host": host_label,
        "remote": remote,
        "workspace_id": grouping_id("workspace_id", pane.get("workspace_id", "")),
        "tab_id": grouping_id("tab_id", pane.get("tab_id", "")),
        "focused": bool(pane.get("focused")),
        # The reason scrollback is worth offering here and not on an agent pane: measured 34-693
        # rows on the shell panes of this host against a flat 0 on every agent pane, and a
        # 400-line `recent` read costs 5ms rather than herdr's multi-second harvest, because
        # there is a real ring to read instead of a TUI to walk.
        "scrollback": scroll.get("max_offset_from_bottom", 0),
        "viewport_rows": scroll.get("viewport_rows", 0),
        "order": order,
    }


def list_panes_from_host(remote=None):
    """One `pane list`, split into (agents, shell panes).

    Split here rather than in two functions because the CLI call is the expensive part -- 12ms
    locally, a full SSH round trip remotely -- and the poll runs it every POLL_INTERVAL.

    The split is also what makes `order` necessary. herdr answers `pane list` in the order the
    operator sees the panes at the desk -- verified against `pane layout` on every tab of this
    host, it is the same split-tree walk, top-left first -- and that order is not derivable from
    anything else in the record: `pane swap` and `pane move` exist, and the pane id's suffix is a
    creation counter (`w6:pH` was opened before `w6:p12`), so neither the layout nor even the
    creation order survives sorting the ids as strings. Splitting one list in two throws the
    interleaving away, so each record keeps its index in the list it came from. Per host, since a
    client only ever compares panes within one tab of one machine.
    """
    session_at_read = active_session_for(remote)
    raw = run_herdr("pane", "list", remote=remote)
    host_label = remote or "local"
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        data = None
    # herdr prints an error to stdout as JSON and exits 1, and run_herdr hands back stdout whatever
    # the exit code, so `{"error": ...}` parses. Only a reply that really holds a pane list counts
    # as one: the upload sweep reads an empty list as "every pane on this host is gone".
    result = data.get("result") if isinstance(data, dict) and "error" not in data else None
    panes = result.get("panes") if isinstance(result, dict) else None
    if not isinstance(panes, list):
        pane_list_ok[host_label] = False
        return [], []
    pane_list_ok[host_label] = True
    refs = {}
    workspace_labels = get_workspace_labels(remote=remote) if panes else {}
    agent_names = get_agent_names(remote=remote) if panes else {}

    agents, shells = [], []
    for order, p in enumerate(panes):
        # The ids are copied verbatim out of herdr -- over SSH for every HERDR_REMOTES target --
        # and land inside quoted strings in clients that do no escaping of their own. A pane
        # whose id could break out of one is dropped here, before anything caches or broadcasts
        # it; there is no pane this relay can usefully name without its id anyway.
        if not accept_id("pane_id", p.get("pane_id")):
            continue
        harness = pane_harness(p)
        if not harness:
            # Recorded even with SHELL_PANES off: the upload gate refuses these panes then, but a
            # live set missing them would read a pane that is plainly there as closed.
            refs[p["pane_id"]] = None
            if SHELL_PANES:
                shells.append(shell_pane_record(p, host_label, remote, order))
            continue
        session = pane_session_ref(p)
        refs[p["pane_id"]] = uploads.ref_key(session)
        if session:
            pane_session_map[p["pane_id"]] = session
        else:
            pane_session_map.pop(p["pane_id"], None)
        # `scroll` says what a scrollback read could ever yield: an agent on the alternate screen
        # reports max_offset_from_bottom 0 (verified across every agent pane on this host), so a
        # client can tell "nothing behind the viewport, don't offer to load older" from "there are
        # 9k lines back there" without a probe read. Shell panes are the ones with a ring; they
        # aren't listed yet, but the field is theirs too.
        scroll = p.get("scroll") or {}
        agents.append({
            "pane_id": p["pane_id"],
            "agent": harness,
            # The agent's name first, the pane's label second. herdr keeps the two apart and
            # `pane list` only carries the latter, which nothing sets by default -- so this field
            # was empty for every agent on the host and clients fell back to the pane id.
            "label": agent_names.get(p["pane_id"]) or p.get("label", ""),
            # Names the space, and stands in for panes that have no label.
            "workspace_label": workspace_labels.get(p.get("workspace_id", ""), ""),
            "status": p.get("agent_status", "unknown"),
            "cwd": p.get("cwd", ""),
            "project": os.path.basename(p.get("cwd", "")),
            "host": host_label,
            "remote": remote,
            "workspace_id": grouping_id("workspace_id", p.get("workspace_id", "")),
            "tab_id": grouping_id("tab_id", p.get("tab_id", "")),
            # A working claude sets its terminal title to what it is doing, so this is live
            # activity rather than a stable session name. Idle and done panes report either
            # nothing or the harness's own banner, which says less than the cwd it would
            # displace on a client, so activity_title drops those.
            "title": activity_title(p.get("terminal_title_stripped"), harness),
            # Which pane herdr itself has in front. Exactly one pane per host is focused, so a
            # client can mark where the operator actually is, and offer to move them (see the
            # `focus` message) instead of only ever listing.
            "focused": bool(p.get("focused")),
            "scrollback": scroll.get("max_offset_from_bottom", 0),
            "viewport_rows": scroll.get("viewport_rows", 0),
            # Where this pane sits in herdr's own `pane list` -- see the docstring. A client that
            # groups panes by tab has no other way back to the order on screen.
            "order": order,
            # Whether this pane names a transcript at all -- the client's cue for offering a
            # history view. The ref itself stays in pane_session_map.
            "has_session": session is not None,
        })
    # A switch that landed mid-read leaves no way to know which session herdr answered for.
    if active_session_for(remote) == session_at_read:
        pane_refs_by_host[host_label] = (session_at_read, refs)
    return agents, shells


def pane_process(pane_id, remote=None):
    """What is actually running in a pane.

    Shell panes are the ones that need this: measured on this host, 20 of them share only 12
    distinct cwd basenames, so eight are indistinguishable from a sibling by directory alone.
    `pane process-info` separates them -- zsh from vim from the build that has been running an
    hour -- for 2.5ms locally. But it is one call per pane, which is one SSH round trip per pane,
    so it is never done for a list; clients ask for it on the pane they are opening.
    """
    raw = run_herdr("pane", "process-info", "--pane", pane_id, remote=remote)
    try:
        info = json.loads(raw).get("result", {}).get("process_info", {})
        foreground = (info.get("foreground_processes") or [{}])[0]
    except (json.JSONDecodeError, AttributeError, TypeError, IndexError):
        return {}
    if not isinstance(foreground, dict):
        return {}
    name = (foreground.get("name") or "").strip()
    if not name:
        return {}
    # Both are the pane's own process table, so they are as trustworthy as anything else herdr
    # reports -- but they end up in a client's UI, so they get the same length ceiling as a label.
    return {"name": name[:64], "cmdline": (foreground.get("cmdline") or "").strip()[:200]}


def pane_layout(pane_id, remote=None):
    """`pane layout` for the tab holding a pane: every pane's rect plus which one is focused."""
    raw = run_herdr("pane", "layout", "--pane", pane_id, remote=remote)
    try:
        layout = json.loads(raw).get("result", {}).get("layout", {})
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(layout, dict) or not layout.get("panes"):
        return None
    return layout


def walk_direction(current, target):
    """Which way herdr should step to get from one pane's rect towards another's.

    Rects are in terminal cells, and a cell is about twice as tall as it is wide, so comparing a
    raw dx against a raw dy picks the wrong axis on splits that look square on screen. Overlap
    decides it without a fudge factor: two panes that share rows are side by side, whatever the
    numbers say, and only when they share none is the move vertical.
    """
    cx0, cy0 = current.get("x", 0), current.get("y", 0)
    cx1, cy1 = cx0 + current.get("width", 0), cy0 + current.get("height", 0)
    tx0, ty0 = target.get("x", 0), target.get("y", 0)
    tx1, ty1 = tx0 + target.get("width", 0), ty0 + target.get("height", 0)
    if ty0 < cy1 and cy0 < ty1:
        if tx0 >= cx1:
            return "right"
        if tx1 <= cx0:
            return "left"
    if ty0 >= cy1:
        return "down"
    if ty1 <= cy0:
        return "up"
    # Nested or overlapping rects -- a zoomed pane, or a layout this does not model. Fall back to
    # whichever centre is further away, so the walk still makes progress instead of refusing.
    if abs((tx0 + tx1) - (cx0 + cx1)) >= abs((ty0 + ty1) - (cy0 + cy1)):
        return "right" if tx0 + tx1 > cx0 + cx1 else "left"
    return "down" if ty0 + ty1 > cy0 + cy1 else "up"


def focus_shell_pane(pane_id, tab_id, remote=None):
    """Focus a pane herdr has no command for.

    `agent focus` takes a pane and walks up to the tab and workspace holding it. There is no
    equivalent for a pane without an agent: `pane focus` only steps to a *neighbour*, by
    direction. So the tab is focused first, and then the pane is reached one step at a time.

    Each step re-reads the layout rather than plotting the whole route from the first one.
    "The pane to the right" is herdr's notion and not ours, so a route computed up front would
    land somewhere else and report success; re-reading also catches the step that moved nothing
    -- a wall, or a layout walk_direction does not model -- and stops instead of looping.

    Costs one `pane layout` per step plus one `pane focus`: about six CLI calls for a four-pane
    tab, 15ms locally. It is user-initiated, never on a timer.
    """
    if tab_id and not _mutate_herdr("tab", "focus", tab_id, remote=remote):
        return False
    previous = None
    for _ in range(PANE_WALK_LIMIT):
        layout = pane_layout(pane_id, remote=remote)
        if layout is None:
            return False
        focused = layout.get("focused_pane_id")
        if focused == pane_id:
            return True
        if focused == previous:
            log.warning("pane walk stalled on %s heading for %s", focused, pane_id)
            return False
        rects = {p.get("pane_id"): (p.get("rect") or {}) for p in layout.get("panes", [])}
        if focused not in rects or pane_id not in rects:
            return False
        previous = focused
        if not _mutate_herdr("pane", "focus", "--direction",
                             walk_direction(rects[focused], rects[pane_id]),
                             "--pane", focused, remote=remote):
            return False
    log.warning("pane walk gave up after %d steps heading for %s", PANE_WALK_LIMIT, pane_id)
    return False


def get_agents_from_host(remote=None):
    return list_panes_from_host(remote=remote)[0]


def get_all_panes():
    agents, shells = list_panes_from_host(remote=None)
    for remote in REMOTES:
        more_agents, more_shells = list_panes_from_host(remote=remote)
        agents.extend(more_agents)
        shells.extend(more_shells)
    return agents, shells


def get_all_agents():
    return get_all_panes()[0]


def get_sessions(remote=None):
    """List herdr sessions for one source as [{"name", "running"}].

    Cached per source for SESSION_LIST_CACHE_TTL: sessions_message() calls
    this once per source on every client connect, each a blocking
    subprocess (ssh with up to a 15s timeout for remotes) on the event
    loop, and herdr_telegram.py opens a fresh WebSocket per button press
    with no X-Herdr-Remote-Command header -- so every press previously
    paid N+1 of these. apply_session_switch()'s validation also goes
    through this cache, which keeps it checking against the same list the
    user was actually shown rather than a fresher one they never saw.
    """
    cached = _session_list_cache.get(remote)
    if cached is not None and time.monotonic() - cached[0] < SESSION_LIST_CACHE_TTL:
        return cached[1]
    raw = run_herdr("session", "list", remote=remote)
    sessions = []
    for line in raw.splitlines():
        parts = line.split()
        if len(parts) < 2 or parts[0] == "name":
            continue
        sessions.append({"name": parts[0], "running": parts[1] == "running"})
    _session_list_cache[remote] = (time.monotonic(), sessions)
    return sessions


def update_pane_maps(agents, shells=()):
    """Register what the poll just saw, and forget what it didn't.

    `shells` defaults to empty so a caller that only has agents cannot accidentally evict every
    shell pane through the stale sweep below -- passing nothing means "no opinion", not "there
    are none". Callers that list both pass both.
    """
    current_pane_ids = {agent["pane_id"] for agent in agents}
    if shells:
        current_pane_ids |= {pane["pane_id"] for pane in shells}
    else:
        # No shell list means the caller has no opinion about shell panes, not that there are
        # none -- keep the ones already known instead of sweeping every one of them as stale.
        current_pane_ids |= set(shell_pane_map)
    for agent in agents:
        pane_id = agent["pane_id"]
        pane_remote_map[pane_id] = agent.get("remote")
        known_panes.add(pane_id)
        agent_cache[pane_id] = agent
        activity_ensure(agent.get("host", "local"), pane_id)
    for pane in shells:
        pane_id = pane["pane_id"]
        pane_remote_map[pane_id] = pane.get("remote")
        known_panes.add(pane_id)
        shell_pane_map[pane_id] = pane
        activity_ensure(pane.get("host", "local"), pane_id)
    activity_note_statuses(agents)

    stale = known_panes - current_pane_ids
    if stale:
        known_panes.difference_update(stale)
        for pane_id in stale:
            # Before pane_remote_map loses the pane, since that map is what names its host. Reusing
            # this sweep rather than reconciling the ledger separately is deliberate: the guard on
            # `shells` above already decides when the caller has a full enough picture to forget
            # anything, and a second policy beside it would be a second thing to keep true.
            activity_forget(pane_host(pane_id), pane_id)
            pane_remote_map.pop(pane_id, None)
            pane_session_map.pop(pane_id, None)
            last_statuses.pop(pane_id, None)
            last_blocked_prompts.pop(pane_id, None)
            agent_cache.pop(pane_id, None)
            shell_pane_map.pop(pane_id, None)
    # Last, so the records carry whatever this call just seeded or bumped.
    stamp_activity(agents)
    stamp_activity(shells)


POLL_GENERATION = 0


def reset_pane_state():
    """Drop all pane-keyed state and invalidate in-flight polls.

    pane_id is session-local: w1:p1 exists in every session. update_pane_maps
    prunes only panes absent from the new list, so a pane_id present in both
    sessions would carry its state across a switch — suppressing a real blocked
    notification, or letting a command route to the wrong session's agent.

    Also drains event_queue: a pre-switch agent_event dequeued after this call
    must not be able to re-seed state under a stale pane_id. Must only ever
    be called from the event-loop thread; POLL_GENERATION += 1 is not atomic.

    Also clears _session_list_cache: a real switch must always be validated
    and displayed against a freshly read session list, never a pre-switch
    one still inside its TTL.
    """
    global POLL_GENERATION
    known_panes.clear()
    agent_cache.clear()
    pane_remote_map.clear()
    last_statuses.clear()
    last_blocked_prompts.clear()
    _session_list_cache.clear()
    while True:
        try:
            event_queue.get_nowait()
        except asyncio.QueueEmpty:
            break
    POLL_GENERATION += 1


def _source_key(host):
    """Map a client-supplied host to a source key, or raise KeyError."""
    if host in (None, "", "local"):
        return None
    if host in REMOTES:
        return host
    raise KeyError(host)


def session_switch_names(host):
    """Session names a switch to `host` may name, or None when the host is unknown.

    BLOCKING -- one `herdr session list`, which is an ssh round trip for a remote. Split out of
    apply_session_switch so a caller on the event loop can read this on a worker thread and still
    run the mutation itself: reset_pane_state drains an asyncio.Queue and bumps POLL_GENERATION,
    neither of which is safe off the loop thread.
    """
    try:
        source = _source_key(host)
    except KeyError:
        return None
    return {entry["name"] for entry in get_sessions(remote=source)}


def apply_session_switch(host, session, ip="", device="", *, names):
    """Point one source at a session. Returns (ok, error_message, changed).

    `names` is the allowlist a named session is checked against -- read it with
    session_switch_names, off the loop. It is keyword-only and has no default on purpose: this
    function must NOT be able to reach a blocking call, and a caller that omits the allowlist
    should fail loudly rather than fall back to reading it here. A falsy `names` therefore
    rejects every named session; only `session=None` (follow herdr's own default) still passes.

    `changed` is False on the no-op path (already-active selection) and on
    any rejection, True only when ACTIVE_SESSIONS was actually mutated.
    Callers must skip the broadcast + re-poll when it's False -- that's the
    expensive part the no-op short-circuit below exists to avoid, and it is
    defeated if the caller runs it anyway.

    Must run on the event-loop thread: reset_pane_state below is not thread-safe.
    """
    try:
        source = _source_key(host)
    except KeyError:
        return False, f"unknown host: {host}", False

    # Re-selecting the already-active session is a no-op: skip the pane-state reset below.
    # `source in ACTIVE_SESSIONS` (not `.get()`) matters here -- a key that
    # has never been set is not the same thing as an explicit None value.
    if source in ACTIVE_SESSIONS and ACTIVE_SESSIONS[source] == session:
        return True, "", False

    if session is not None:
        if not isinstance(session, str):
            # session lands in a set-membership check next; a list/dict is
            # unhashable there and would raise instead of being rejected.
            return False, f"unknown session: {session}", False
        if session not in (names or frozenset()):
            return False, f"unknown session: {session}", False

    ACTIVE_SESSIONS[source] = session
    try:
        _save_active_sessions()
    except Exception:
        # A save failure must not half-apply the switch: pane state still
        # has to reset and the action still has to audit, or stale
        # pane-keyed state survives under the newly active session.
        log.exception("failed to persist active sessions: host=%s session=%s", host, session)
    reset_pane_state()
    audit("session_switch", ip, device, "", f"host={host} session={session}")
    log.info("session switch: host=%s session=%s", host, session)
    return True, "", True


SESSION_REFRESH_EVERY = 15   # poll cycles; 30s at POLL_INTERVAL=2
SESSION_LIST_CACHE_TTL = SESSION_REFRESH_EVERY * POLL_INTERVAL   # 30s


def sessions_message():
    """Per-source session lists and the active selection for each."""
    sources = []
    for source in [None, *REMOTES]:
        sources.append({
            "host": "local" if source is None else source,
            "active": active_session_for(source),
            "sessions": get_sessions(remote=source),
        })
    return {"type": "sessions", "sources": sources}


async def broadcast_sessions():
    gen = POLL_GENERATION
    msg = await asyncio.to_thread(sessions_message)
    # This guard is load-bearing now that the line above yields: sessions_message runs one
    # `herdr session list` per source on a worker thread, so a session_switch CAN land while
    # this message is being built, and the message it would carry is then already wrong.
    #
    # It does NOT cover the real staleness window: broadcast() below awaits
    # ws.send() once per client, so a switch landing mid fan-out can still
    # let a client late in that loop see a pre-switch `active` value. That
    # window is shared by every message type, self-heals within one
    # refresh cycle (~30s), and closing it means touching broadcast()
    # itself.
    if gen != POLL_GENERATION:
        return          # a switch landed while building this; the message is stale
    await broadcast(msg)


# How often the tab/workspace hierarchy is re-read, in poll ticks. `pane list` already carries
# every pane's workspace_id and tab_id, but only the ids: the labels the operator sees, the
# numbering, and which one is focused live in `workspace list` and `tab list`. Two more CLI calls
# per host -- 4ms each locally, one SSH round trip each remotely -- against a hierarchy that only
# changes when someone creates, closes, renames or focuses something. So: its own slower cadence,
# plus a forced refresh after any message that moves it (see spaces_dirty).
SPACES_POLL_INTERVAL = 5
spaces_dirty = True
_spaces_ticks = 0


def get_spaces_from_host(remote=None):
    """The workspaces and tabs one herdr reports, flattened and tagged with their host."""
    host_label = remote or "local"
    workspaces = []
    tabs = []

    raw = run_herdr("workspace", "list", remote=remote)
    try:
        listed = json.loads(raw).get("result", {}).get("workspaces", [])
    except (json.JSONDecodeError, AttributeError):
        listed = []
    for w in listed:
        # Same rule as a pane: the record's OWN id is what names it to a client, so a workspace
        # that cannot be named safely is not listed at all.
        if not accept_id("workspace_id", w.get("workspace_id")):
            continue
        worktree = w.get("worktree") or {}
        workspaces.append({
            "workspace_id": w["workspace_id"],
            # herdr's own label -- the repo or directory name the operator named the space, not
            # the basename of some pane's cwd, which is what a client has to guess from `agents`.
            "label": w.get("label", ""),
            "number": w.get("number", 0),
            "focused": bool(w.get("focused")),
            "tab_count": w.get("tab_count", 0),
            # Every pane, agent or not. The relay only lists agent panes, so the difference is
            # exactly how much of this workspace a client cannot see yet.
            "pane_count": w.get("pane_count", 0),
            "active_tab_id": grouping_id("active_tab_id", w.get("active_tab_id", "")),
            "repo": worktree.get("repo_name", ""),
            "host": host_label,
            "remote": remote,
        })

    raw = run_herdr("tab", "list", remote=remote)
    try:
        listed = json.loads(raw).get("result", {}).get("tabs", [])
    except (json.JSONDecodeError, AttributeError):
        listed = []
    for t in listed:
        if not accept_id("tab_id", t.get("tab_id")):
            continue
        tabs.append({
            "tab_id": t["tab_id"],
            "workspace_id": grouping_id("workspace_id", t.get("workspace_id", "")),
            # Defaults to the tab number as a string, so it is only interesting once someone
            # renames it -- but then it is the only place that name exists.
            "label": t.get("label", ""),
            "number": t.get("number", 0),
            "focused": bool(t.get("focused")),
            "pane_count": t.get("pane_count", 0),
            "host": host_label,
            "remote": remote,
        })

    return workspaces, tabs


def get_all_spaces():
    workspaces, tabs = get_spaces_from_host(remote=None)
    for remote in REMOTES:
        more_workspaces, more_tabs = get_spaces_from_host(remote=remote)
        workspaces.extend(more_workspaces)
        tabs.extend(more_tabs)
    return {"workspaces": workspaces, "tabs": tabs}


def update_space_maps(spaces):
    workspace_remote_map.clear()
    tab_remote_map.clear()
    for w in spaces["workspaces"]:
        workspace_remote_map[(w["host"], w["workspace_id"])] = w["remote"]
    for t in spaces["tabs"]:
        tab_remote_map[(t["host"], t["tab_id"])] = t["remote"]


def refresh_spaces(force=False):
    """Re-read the hierarchy when it is due, and return whatever the cache holds now."""
    global spaces_dirty, _spaces_ticks
    if force or spaces_dirty or _spaces_ticks % SPACES_POLL_INTERVAL == 0:
        spaces = get_all_spaces()
        # An empty result means the CLI call failed (herdr always has at least one workspace);
        # keep the last good hierarchy rather than blanking every client's chip strip.
        if spaces["workspaces"]:
            spaces_cache["workspaces"] = spaces["workspaces"]
            spaces_cache["tabs"] = spaces["tabs"]
            update_space_maps(spaces_cache)
        spaces_dirty = False
    _spaces_ticks += 1
    return spaces_cache


def mark_spaces_dirty():
    """Ask the next poll to re-read the hierarchy instead of waiting out the slow cadence."""
    global spaces_dirty
    spaces_dirty = True


def resolve_space(kind, ident, host=""):
    """Which host owns this workspace/tab id, as (ok, remote, error).

    Ids are unique per herdr, not across hosts: two machines both call their first workspace w1.
    A client that sees more than one host therefore has to say which one it means. Clients that
    send no host are served while the id is unambiguous and refused when it is not -- guessing
    would mutate a tab on the wrong machine.
    """
    table = workspace_remote_map if kind == "workspace" else tab_remote_map
    if not ident:
        return False, None, f"{kind}_id required"
    if host:
        if (host, ident) not in table:
            return False, None, f"unknown {kind}_id"
        return True, table[(host, ident)], ""
    matches = {h: r for (h, i), r in table.items() if i == ident}
    if not matches:
        return False, None, f"unknown {kind}_id"
    if len(matches) > 1:
        return False, None, f"{kind}_id {ident} exists on {', '.join(sorted(matches))}; host required"
    return True, next(iter(matches.values())), ""


# A label a client wants written into herdr's own UI, or "" if it is not one.
MAX_LABEL_LEN = 64


def clean_label(label):
    """Collapse a client-supplied name to something safe to hand a CLI as a positional argument.

    A leading dash would be parsed as a flag, and a newline or control character would be written
    straight into herdr's tab strip, so neither survives.
    """
    label = re.sub(r"[\x00-\x1f\x7f]", " ", str(label or "")).strip()
    if not label or label.startswith("-") or len(label) > MAX_LABEL_LEN:
        return ""
    return label


# Source for every read the relay makes on its own initiative (poll loop, respond, send_keys).
#
# `visible` -- the rendered viewport -- NOT `recent`. In text format a `recent` read of more lines
# than the pane is tall makes herdr harvest an alt-screen agent's scrollback through the agent's
# own mouse-scroll interface. Measured on herdr 0.8.0: 200 lines took 6.2s, 400 took 12.7s
# (~31ms/line), it only works while the agent is idle, it is not even deterministic (a first
# attempt returned the viewport and nothing else), and the operator watches their terminal scroll
# up and snap back once per read. This function runs on every poll tick for every blocked pane and
# again before every respond/send_keys, so it has to be free. `visible` is immune by construction:
# it IS the rendered grid, clamped to it however many lines are asked for.
#
# The conversation history the harvest was reaching for is not this function's job -- see
# get_history: it belongs in the agent's own transcript, which has real message boundaries and
# costs nothing.
PROMPT_READ_SOURCE = "visible"

# Sources herdr accepts on `pane read` (CLI spelling -- the socket wants recent_unwrapped, the CLI
# wants recent-unwrapped), and the line ceiling herdr silently enforces.
READ_SOURCES = {"visible", "recent", "recent-unwrapped", "detection"}
MAX_READ_LINES = 1000


def read_pane(pane_id, remote=None):
    raw = run_herdr("pane", "read", pane_id, "--lines", "100", "--source", PROMPT_READ_SOURCE, remote=remote)
    lines = [l for l in raw.splitlines() if l.strip() and not CHROME_RE.search(l)]
    display_lines = lines[-50:]
    question = detect_question("\n".join(lines))
    if question and question["text"] and question["text"] not in display_lines:
        option_start = next(
            (
                index for index in range(len(display_lines) - 1, -1, -1)
                if QUESTION_OPTION_RE.match(display_lines[index].strip().strip("\u2502|").strip())
            ),
            None,
        )
        if option_start is not None:
            while option_start > 0 and QUESTION_OPTION_RE.match(
                display_lines[option_start - 1].strip().strip("\u2502|").strip()
            ):
                option_start -= 1
        else:
            option_start = 0
        display_lines.insert(option_start, question["text"])
    return "\n".join(display_lines)


def detect_question(text):
    blocks = []
    current = []
    current_start = None
    lines = text.splitlines()
    for line_index, raw_line in enumerate(lines):
        line = raw_line.strip().strip("\u2502|").strip()
        match = QUESTION_OPTION_RE.match(line)
        if not match:
            if current:
                blocks.append((current_start, current))
                current = []
                current_start = None
            continue
        if current_start is None:
            current_start = line_index
        marker = match.group("marker")
        current.append({
            "label": match.group("label").strip(),
            "selected": bool(match.group("cursor")),
            "multi": marker in {"\uf046", "\uf096", "\uf14a", "\u2610", "\u2611", "[ ]", "[x]", "[X]"},
            "checked": marker in {"\uf046", "\uf14a", "\u2611", "[x]", "[X]"},
        })
    if current:
        blocks.append((current_start, current))

    for block_start, block in reversed(blocks):
        has_other = any(option["label"] == QUESTION_OTHER for option in block)
        has_done = any("Done selecting" in option["label"] for option in block)
        if has_other or has_done:
            question_lines = []
            for raw_line in reversed(lines[:block_start]):
                line = raw_line.strip().strip("\u2502|").strip()
                if not line:
                    if question_lines:
                        break
                    continue
                if (
                    "submit" in line.casefold()
                    or re.fullmatch(r"[\W_]*ask[\W_]*", line, re.IGNORECASE)
                    or not any(character.isalnum() for character in line)
                ):
                    if question_lines:
                        break
                    continue
                question_lines.append(line)
            question_text = " ".join(reversed(question_lines))
            return {
                "options": block,
                "selected_index": next(
                    (index for index, option in enumerate(block) if option["selected"]),
                    0,
                ),
                "multi": any(option["multi"] for option in block) or has_done,
                "text": question_text,
            }
    return None


def detect_approval_options(text):
    lower = text.lower()
    if "yes, single permission" in lower:
        return TOOL_OPTIONS
    if "approve all pending" in lower:
        return SUBAGENT_OPTIONS
    return []


# Claude Code draws every approval and question as a numbered menu:
#
#    Do you want to proceed?
#    ❯ 1. Yes
#      2. Yes, and always allow access to /tmp from this project
#      3. Yes, and switch to auto mode · auto mode handles these prompts
#         for you
#      4. No
#    Esc to cancel · Tab to amend
#
# None of that says "yes, single permission", so detect_approval_options() above finds nothing
# and every client shows a blocked Claude with no way to answer it. The menu is driven by real
# number keys -- exactly what `send_keys` delivers -- so the labels are harvested here and
# clients bind key N to option N.
#
# gemini-cli marks the selected row with `●` instead, and draws its menus inside a box, so every
# row starts with the border `│`:
#
#    │ ● 1. Allow once                │
#    │   2. Allow for this session    │
#
# BOX_ROW_RE takes the borders off a row before NUMBERED_OPTION_RE reads it, which keeps the
# column test for a wrapped label the same inside a box as outside one.
NUMBERED_OPTION_RE = re.compile(r"^(\s*(?:[❯>›»▶●]\s*)?)(\d{1,2})[.)]\s+(\S.*?)\s*$")
BOX_ROW_RE = re.compile(r"^\s*│(.*?)(?:│\s*)?$")


def unboxed(line):
    """`line` without the box border gemini-cli draws on each side of it."""
    match = BOX_ROW_RE.match(line)
    return match.group(1) if match else line


# Claude draws a MULTI-SELECT question (AskUserQuestion with multiSelect) as a numbered menu
# whose rows carry a checkbox, with one description line per option:
#
#     ←  ☐ Caps  ✔ Submit  →
#     Which capabilities?
#     ❯ 1. [ ] Color output
#       Use ANSI colors in rendered output.
#       2. [✔] Nerd Font
#       Assume a Nerd Font is installed and use its glyphs/icons.
#       5. [ ] Type something
#          Submit
#       6. Chat about this
#     Enter to select · ↑/↓ to navigate · Esc to cancel
#
# Live-probed on claude 2.1.269 / herdr 0.9.0: pressing a row's DIGIT toggles that row's box and
# leaves the menu up (the header's own box goes ☐ -> ☒); `Right` walks to the Submit tab, which
# is an ordinary numbered menu ("1. Submit answers", "2. Cancel"). Digits are absolute -- they do
# not depend on where the cursor sits -- which is what makes this drivable from a client that
# only ever sends one key, and it is why this needs no cursor arithmetic the way omp's does.
#
# detect_numbered_options() cannot see this menu at all. Every option carries a description line
# indented to exactly the number column, which is neither the next number nor a DEEPER-indented
# continuation, so the run resets on the first description and never reaches the two options a
# menu needs. Measured against a live pane it returns [] -- which is why a multi-select question
# reached every client as `interaction: "prompt"` with no options and nothing to tap. A separate
# detector is cheaper than widening that rule and cannot regress the approval menus it was
# written for, because an approval row has no `[ ]` in it.
# The LABEL IS OPTIONAL, which is the whole reason this is one regex rather than two: the
# free-text row loses its label the moment it becomes the input (`5. [ ] Type something` renders
# as `5. [✔]`), and a row that vanished from the run would break the numbering every reader here
# counts on. detect_checkbox_options drops the unlabelled rows afterwards -- a row with no label
# is not an option a client can name -- but checkbox_rows still counts them.
CHECKBOX_ROW_RE = re.compile(
    r"^\s*(?P<cursor>[❯>›»▶]\s*)?(?P<number>\d{1,2})[.)]\s+"
    r"\[(?P<marker>[ xX✔✓]?)\]"
    r"(?:\s+(?P<label>\S.*?))?\s*$"
)
CHECKBOX_CHECKED = {"x", "X", "✔", "✓"}
# The menu's own "Submit" line, which sits directly under the free-text row and carries no number
# of its own. Stepping off the input lands the cursor on it, and Enter there opens the review
# screen -- the same place the Submit TAB leads, reached without a tab walk.
INLINE_SUBMIT_RE = re.compile(r"^\s*[❯>›»▶]\s*Submit\s*$")
# Claude asks at most a handful of questions in one group; each is a tab, and Submit is the tab
# past the last of them. Bounds the walk in submit_checkbox_question so a screen that never
# reaches a review cannot press Right forever.
QUESTION_TAB_LIMIT = 6


# The free-text row of a question menu ("Type something", omp's "Other (type your own)").
# Excluded from the prompt_id hash because CHOOSING it deletes its own label: the row becomes an
# input, `5. [ ] Type something` renders as `5. [✔]`, and the label set the id is computed over
# drops from five to four. The id would change at the exact moment the reader starts typing, and
# the Send that follows would be refused as "prompt changed" -- the answer they just typed thrown
# away. It is never a discriminator between two questions anyway: every menu has one.
QUESTION_FREE_TEXT_LABELS = {
    "type something", "type something.", QUESTION_OTHER.casefold(),
}


def hashable_option_labels(rows):
    return [
        row["label"] for row in rows
        if row["label"].casefold() not in QUESTION_FREE_TEXT_LABELS
    ]


# Claude keeps its own viewport: new output above pushes the menu below the fold and it draws
# "1 new message (ctrl+End)" / "Jump to bottom (ctrl+End)" where the footer would be. A
# `--source visible` read -- which is the only kind anything on a timer may do -- then returns a
# screen with NO menu on it, and every question handler reads that as "the question is gone".
# Measured: with the pane scrolled, toggling Push, Widgets and Telegram all returned False and
# changed nothing, while the same three succeeded once the pane was at the bottom. Matched on
# whitespace-normalised text for the same reason custom_editor_active is: it is a footer, and a
# footer wraps.
def pane_scrolled_away(text):
    return "(ctrl+end)" in " ".join(text.split()).lower()


def reveal_question_menu(pane_id, remote=None):
    """Bring a scrolled-away menu back into the viewport, and answer with the fresh screen.

    ctrl+End is claude's own "jump to bottom", and it is the key claude itself advertises in the
    indicator above. It goes out as CSI bytes through send-text because herdr's validator refuses
    every spelling of End (see key_escape_sequence). This moves the operator's view -- but only
    to the question they are being asked to answer, and only when a client has just tried to
    answer it.
    """
    sequence = key_escape_sequence("ctrl+End")
    if not sequence or not _mutate_herdr(
        "pane", "send-text", pane_id, sequence, remote=remote
    ):
        return None
    time.sleep(0.2)
    return read_pane(pane_id, remote=remote)


def question_screen(pane_id, remote=None):
    """The pane's screen, scrolled back to the question if it had drifted off the viewport."""
    content = read_pane(pane_id, remote=remote)
    if detect_checkbox_options(content) or not pane_scrolled_away(content):
        return content
    return reveal_question_menu(pane_id, remote=remote) or content


def checkbox_rows(text):
    """The last `N. [ ] …` checkbox run on screen, or [] when there is none.

    Each row is {"number", "label", "checked", "cursor"}, where `number` is the key that toggles
    it. A run counts up from 1, and a line matching nothing is SKIPPED rather than ending the run,
    because a description sits between every pair of options by construction. Two rows are the
    minimum, so a lone "1. [ ] x" in ordinary output is not a menu, and the last complete run wins
    -- the menu is drawn under whatever the agent printed earlier, exactly as in
    detect_numbered_options.

    EVERY reader of this menu goes through here, because the four of them disagreeing is not a
    theoretical risk: they used to, and it broke the feature outright. detect_checkbox_options
    took the last run while free_text_row_number, free_text_value and checkbox_field_focused took
    `max()` over the whole screen -- so an agent that had printed its own numbered checklist above
    the question ("7. [ ] write the changelog") made those three point at a row of the CHECKLIST.
    Measured on such a screen: the options read 1..3 correctly, the free-text row read 7, its
    value read "write the changelog", and typing mode was never detected -- which left the card
    drawing option buttons whose digits were typed INTO the reader's answer, Submit pressing
    `Right` from inside the input (which does nothing), and the text walked six rows down a
    four-row menu before being sent.
    """
    best = []
    current = []
    for line in text.splitlines():
        match = CHECKBOX_ROW_RE.match(line)
        if not match:
            continue
        label = match.group("label")
        row = {
            "number": int(match.group("number")),
            "label": (label or "").strip(),
            "checked": match.group("marker") in CHECKBOX_CHECKED,
            "cursor": bool(match.group("cursor")),
        }
        if row["number"] == 1:
            current = [row]
        elif current and row["number"] == current[-1]["number"] + 1:
            current.append(row)
        else:
            current = []
            continue
        if len(current) >= 2:
            best = list(current)
    return best


def detect_checkbox_options(text):
    """The rows of that menu a client can be offered: the ones that still carry a label."""
    return [
        {"number": row["number"], "label": row["label"], "checked": row["checked"]}
        for row in checkbox_rows(text) if row["label"]
    ]


# Any numbered menu row, with the cursor captured. Looser than CHECKBOX_ROW_RE because the cursor
# can be parked on a row that carries no checkbox at all ("6. Chat about this").
MENU_CURSOR_RE = re.compile(r"^\s*(?P<cursor>[❯>›»▶]\s*)?(?P<number>\d{1,2})[.)]\s")


def menu_cursor_row(text):
    """The number of the menu row the cursor sits on, or None."""
    for line in text.splitlines():
        match = MENU_CURSOR_RE.match(line)
        if match and match.group("cursor"):
            return int(match.group("number"))
    return None


def free_text_row(text):
    """A checkbox menu's free-text row, or None.

    It is the LAST row of the run: claude puts it under the real options, with "Chat about this"
    -- which carries no checkbox -- below that. Its label cannot be used to find it, because the
    row holds whatever has been typed into it a keystroke after it opens.
    """
    rows = checkbox_rows(text)
    return rows[-1] if rows else None


def free_text_row_number(text):
    """The number of that row -- the digit that ticks it -- or None."""
    row = free_text_row(text)
    return row["number"] if row else None


def free_text_value(text):
    """What has been typed into a checkbox menu's free-text row, or "".

    The row shows its placeholder ("Type something") until the first keystroke and the typed text
    afterwards, so the placeholder reads as content unless it is named. Reported on the card as
    `text_value`, because a client that cannot see what is already in the row cannot offer to
    clear it -- and the pane mirror is the only other place it appears.
    """
    row = free_text_row(text)
    if not row:
        return ""
    return "" if row["label"].casefold() in QUESTION_FREE_TEXT_LABELS else row["label"]


def focus_menu_row(pane_id, content, number, remote=None):
    """Walk the menu cursor onto one row, which is what OPENS that row if it is the input.

    Pressing a row's digit ticks its box and nothing else: measured, tapping "Type something"
    left the cursor on row 1, no field open, custom_editor_active False -- so the reader got a
    ticked box, no text box, no keyboard, and a Send that the relay then refused outright with
    "free-text response requires a detected question". The field opens when the CURSOR reaches
    the row, which is a walk, not a keypress.
    """
    current = menu_cursor_row(content)
    if current is None:
        return False
    if current == number:
        return True
    direction = "Down" if number > current else "Up"
    return _mutate_herdr(
        "pane", "send-keys", pane_id, *([direction] * abs(number - current)), remote=remote
    )


def checkbox_field_focused(text):
    """True when the cursor sits on a checkbox menu's free-text row, so typing lands in the pane.

    custom_editor_active() cannot answer this for a checkbox menu, and believing it could is what
    made "Type something" a dead end. Its signal is the footer gaining "ctrl+g to edit in <editor>"
    -- which on THIS menu appears as soon as the free-text row is TICKED and stays while the
    cursor is somewhere else entirely. Measured: with the row ticked and the cursor parked on
    "Chat about this", the footer still advertised ctrl+g, so every client switched to its
    text-only branch, dropped all four checkboxes and the Submit button, and offered no way back
    -- the question became unanswerable from the phone.

    The free-text row is the LAST checkbox row of the menu (claude puts it under the real options
    and "Chat about this", which carries no checkbox, below that), so the cursor being on it is
    the discriminator. Reading the row's LABEL instead does not work: it is empty while the input
    is untouched but holds whatever has been typed a keystroke later.
    """
    row = free_text_row(text)
    return bool(row) and row["cursor"]


# How many trailing lines the footer may occupy. It is one line on a wide pane and wraps to two
# or three on a narrow one, which is the whole reason this feature exists.
QUESTION_FOOTER_TAIL_LINES = 4


def question_footer_at_bottom(text):
    """True when the dialog's footer is the last thing on the screen.

    A live prompt owns the bottom of its pane. The SAME menu as ordinary output -- an agent that
    printed one, a transcript being read back, a session testing this very feature -- has the
    agent's own composer and status line below it, and is not a question anybody can answer.

    Without this the probe promoted such a pane to `blocked` and served another pane's option
    list on it; the checkbox dock then replaced the reply box, so the reader could not even type
    a message to the agent whose pane it actually was. Reported from the phone, and reproduced
    exactly: the live menu and the same menu with a prompt under it both answered True.

    The screen this reads has already been through read_pane, whose CHROME_RE drops any line
    holding a LOWERCASE `esc to cancel`. Claude writes `Esc`, so the footer survives -- see the
    note on CHROME_RE, because that is a coupling between two rules that look unrelated.
    """
    lines = [line for line in text.splitlines() if line.strip()]
    tail = " ".join(" ".join(lines[-QUESTION_FOOTER_TAIL_LINES:]).split()).lower()
    return "esc to cancel" in tail and (
        "enter to select" in tail or "enter to confirm" in tail
    )


def pane_awaiting_answer(text):
    """True when this screen is a question waiting to be answered, whatever herdr's status says.

    herdr decides `blocked` from the dialog's own footer, and that footer WRAPS. claude's question
    footer -- "Enter to select · ↑/↓ to navigate · Esc to cancel" -- is 49 cells, and its rule
    (`live_blocked_form`, priority 980) needs `esc to cancel` as a literal after the last
    horizontal rule. On a pane narrower than that the phrase is split across two lines, the
    literal is not found, and detection falls through to `live_prompt_box` (950, **idle**).

    Measured on one pane, one question, two widths: 103 columns answered
    `state: blocked, rule: live_blocked_form`; 46 columns answered `state: idle, rule:
    live_prompt_box`. The control is claude's own trust dialog, whose footer is 32 cells and does
    not wrap -- herdr reports that one blocked at 46 columns.

    A pane's width is not a setting: it follows whatever terminal is attached, so connecting to
    the host from a phone shrinks every pane to the handset's width. The question is therefore
    least likely to be noticed in exactly the situation a remote client is the only way to answer
    it. This is the relay declining to inherit that.

    Matched on whitespace-normalised text, which is the entire point -- it is the wrap, not the
    words, that herdr's rule loses. The checkbox menu short-circuits because its rows are
    unambiguous on their own: `N. [ ] Label` twice over is an AskUserQuestion and nothing else.
    """
    # The footer is checked FIRST and at the bottom, because it is the only thing that separates
    # a question from a picture of one. A checkbox menu is unmistakable in shape but says nothing
    # about whether it is live.
    if not question_footer_at_bottom(text):
        return False
    return bool(detect_checkbox_options(text)) or bool(detect_numbered_options(text))


# A horizontal rule: box-drawing or ASCII dashes only, at least three of them. Used by
# detect_numbered_options to step over a divider drawn inside a menu.
MENU_RULE_RE = re.compile(r"^[\u2500-\u257f\u2014\u2013\-=_]{3,}$")


def detect_numbered_options(text):
    """Labels of the last `1.`..`N.` menu on screen, in order, or [] when there is none.

    A run starts at `1.`, must count up by one per line, and ends at the first line that is
    neither the next number nor a deeper-indented continuation of the previous label (Claude
    wraps long options onto indented lines; the dialog's own footer is indented less than the
    numbers, so it terminates the run instead of being glued onto the last option). Two options
    are the minimum, so a stray "1." in ordinary output is not mistaken for a menu. The LAST
    complete run wins because a blocked pane draws its menu under whatever the agent printed
    earlier, and that earlier output may itself contain a numbered list.
    """
    best = []
    current = []
    number_col = None
    for line in map(unboxed, text.splitlines()):
        match = NUMBERED_OPTION_RE.match(line)
        if match:
            number = int(match.group(2))
            if number == 1:
                current = [match.group(3)]
                number_col = len(match.group(1))
            elif current and number == len(current) + 1:
                current.append(match.group(3))
            else:
                current = []
                number_col = None
            if len(current) >= 2:
                best = list(current)
            continue
        stripped = line.strip()
        if not stripped:
            continue
        if current and MENU_RULE_RE.match(stripped):
            # Claude draws a rule between the answers it was given and the two it always adds
            # ("Type something.", "Chat about this"). The rule sits at column 0, so it is neither
            # the next number nor a deeper-indented continuation and it ended the run -- losing
            # every option below it. On a question menu that is the LAST option, which no client
            # could then reach. It carries no label, so skipping it cannot invent one, and a run
            # still ends at the first line that is genuinely neither.
            continue
        indent = len(line) - len(line.lstrip())
        if current and number_col is not None and indent > number_col:
            current[-1] = f"{current[-1]} {stripped}"
            if len(current) >= 2:
                best = list(current)
            continue
        current = []
        number_col = None
    return best


def numbered_option_key(text, options):
    """The key that picks `text` from a numbered menu, or None when nothing matches.

    Accepts the bare number ("2") or an option's label, case-insensitively, either in full or
    up to its first comma -- so "yes" picks "Yes" and "no" picks "No" even when the fuller
    labels are "Yes, and always allow ..." / "No, and tell Claude ...". The first match wins.
    """
    if not options:
        return None
    if text.isdigit() and 1 <= int(text) <= len(options):
        return text
    wanted = text.casefold()
    for index, label in enumerate(options, start=1):
        if wanted in {label.casefold(), label.split(",")[0].strip().casefold()}:
            return str(index)
    return None


def detect_options(text):
    approval_options = detect_approval_options(text)
    if approval_options:
        return approval_options
    question = detect_question(text)
    if not question:
        return []
    return [
        option["label"]
        for option in question["options"]
        if option["label"] != QUESTION_OTHER and "Done selecting" not in option["label"]
    ]


def custom_editor_active(text):
    """True when a free-text field on the pane has focus, so typed text must be sent AS TEXT.

    Claude's "Type something." is not a second screen. Choosing it leaves the whole numbered
    menu on display and turns that one row into an inline input -- so the option list still
    parses, the relay still read it as a menu, and everything a reader typed was matched against
    the labels and sent as a KEY PRESS. A digit landed in the field as a character ("3", then
    "33" on the second try), a sentence that happened to equal a label pressed that label's
    number, and anything else was refused outright as "free-text response requires a detected
    question". The menu never closed, because nothing had been selected.

    The one thing that changes between the two states is the dialog's own footer: it gains
    "ctrl+g to edit in <editor>" exactly while the field has focus. The editor name is the
    reader's $EDITOR, so only the invariant half is matched. Verified against captures of all
    four states -- cursor on an ordinary option (absent), cursor on the field (present), and the
    field holding one and two typed characters (present).

    Matched against the screen with its WHITESPACE NORMALIZED, because every literal here lives
    in a footer and a footer wraps. Measured on a 46-column pane -- the width a herdr pane really
    has on this host -- the footer breaks mid-phrase, as "... ctrl+g to" / "edit in Nvim . Esc to
    cancel" on two lines, and a plain `in` against that finds nothing: the field was open, this
    returned False, and the relay went on offering option buttons that could only ever type their
    own label into the reader's answer. Joining on whitespace costs one split and makes the match
    independent of where the terminal happened to break the line.
    """
    flat = " ".join(text.split())
    return (
        "Enter your response:" in flat
        or ("Custom answer:" in flat and "submit" in flat.lower())
        or "ctrl+g to edit in" in flat.lower()
    )


def question_prompt_id(pane_id, content):
    question = detect_question(content)
    if not question:
        checkbox = detect_checkbox_options(content)
        if checkbox:
            # Hash the LABELS ONLY. The whole point of this menu is that a tap flips `[ ]` to
            # `[✔]` in place, so an id computed over the markers would change on every toggle
            # and the NEXT toggle would be refused as "question changed" -- the feature would
            # work exactly once per question. Same reason the two branches below hash labels
            # rather than the screen.
            signature = json.dumps(
                {"pane_id": pane_id, "checkbox": hashable_option_labels(checkbox)},
                sort_keys=True,
            )
            return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]
        numbered = detect_numbered_options(content)
        if numbered:
            # A Claude approval/question menu sits inside a live status region -- an elapsed
            # timer ("· 5s"), a token counter ("↑ 21 tokens"), a "Unfurling…" spinner, a usage-
            # percent line -- that repaints every second while the menu itself does not change.
            # Hashing the whole screen (the else branch) made the id churn once or twice per
            # poll, so the prompt_id a client echoed back with its tap was already stale and the
            # tap was refused as "prompt changed". Hash only the option labels: stable while
            # the same menu is up, and still different for a menu with different options (the
            # stale-prompt guard the id exists for). The omp branch below hashes its labels for
            # the same reason.
            signature = json.dumps({"pane_id": pane_id, "numbered": numbered}, sort_keys=True)
            return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]
        normalized = " ".join(content.split())
        return hashlib.sha256(f"{pane_id}\n{normalized}".encode("utf-8")).hexdigest()[:20]
    labels = [
        option["label"] for option in question["options"]
        if option["label"] != QUESTION_OTHER and "Done selecting" not in option["label"]
    ]
    signature = json.dumps(
        {
            "pane_id": pane_id,
            "question": question["text"],
            "multi": question["multi"],
            "labels": labels,
        },
        sort_keys=True,
    )
    return hashlib.sha256(signature.encode("utf-8")).hexdigest()[:20]


def prompt_matches(pane_id, prompt_id, remote=None):
    if not prompt_id:
        return False
    # question_screen, not read_pane: a menu that has merely scrolled off the viewport is still
    # the same question, and answering "the question changed" to it sent the reader back to a
    # card that was already correct.
    return question_prompt_id(pane_id, question_screen(pane_id, remote=remote)) == prompt_id


def blocked_message(pane_id, agent, project, host, content):
    question = detect_question(content) if agent == "omp" else None
    options = detect_options(content) if agent == "omp" else detect_approval_options(content)
    # omp has its own question grammar; everything else falls back to a Claude-style 1..N menu.
    # The checkbox menu is looked for FIRST of those two, because the two overlap in shape and
    # only this one must not be answered by pressing a number once: a digit here toggles a box,
    # and nothing is delivered to the agent until Submit. A client that saw it as an ordinary
    # numbered menu would report the question answered while the agent still sat there blocked.
    checkbox = [] if agent == "omp" or options else detect_checkbox_options(content)
    numbered = (
        agent != "omp" and not options and not checkbox and detect_numbered_options(content)
    )
    if numbered:
        options = numbered
    omp_multi = bool(question and question["multi"])
    multi = omp_multi or bool(checkbox)
    if checkbox:
        multi_options = [row["label"] for row in checkbox]
        selected_options = [row["label"] for row in checkbox if row["checked"]]
    elif omp_multi:
        multi_options = options
        selected_options = [
            option["label"] for option in question["options"]
            if option["multi"] and option["label"] != QUESTION_OTHER
            and "Done selecting" not in option["label"] and option["checked"]
        ]
    else:
        # A question that is not multi has no checked rows to report by construction:
        # question["multi"] is `any(option["multi"]) or has_done`, so its being false means no
        # option carries a marker at all. This was the same comprehension as above, spelled out
        # for a case where it could only ever return [].
        multi_options = []
        selected_options = []
    return {
        "type": "blocked",
        "pane_id": pane_id,
        "agent": agent,
        "project": project,
        "host": host,
        "prompt": content[-500:],
        "prompt_id": question_prompt_id(pane_id, content),
        "options": [] if multi else options,
        "multi_options": multi_options,
        "selected_options": selected_options,
        # "omp_question" is omp's arrow-key grammar and is left exactly as it was. A checkbox
        # menu is the same PROTOCOL shape -- multi_options, selected_options, question_toggle,
        # question_submit -- driven by different keys, so it gets its own name rather than
        # borrowing one that would be a lie on a claude pane. herdi-mac, herdi-ios and herdi-win
        # switch on `multi` alone and need no change; the web app checks this field and accepts
        # both.
        "interaction": (
            "omp_question" if question
            else "multi_question" if checkbox
            else "numbered" if numbered
            else "prompt"
        ),
        # A text field on the pane has focus. The menu is still drawn and still parses -- Claude's
        # "Type something." turns one of its own rows into an input rather than opening a second
        # screen -- so nothing else in this message distinguishes the two states, and a client
        # that draws option buttons here draws buttons that cannot work: the field takes every
        # digit as a character, and the arrow keys are the only way back to the list. Clients
        # older than this field ignore it and behave exactly as they did.
        # A checkbox menu answers this itself (see checkbox_field_focused). Everything else keeps
        # the footer test, which was verified against all four states of claude's SINGLE-select
        # menu and is not disturbed here.
        "text_field": checkbox_field_focused(content) if checkbox else custom_editor_active(content),
        # What is already typed into the free-text row, so a client can show it and offer to
        # clear it. Empty for every other kind of prompt.
        "text_value": free_text_value(content) if checkbox else "",
        "multi": multi,
        "update": False,
    }


def pane_is_omp(pane_id, remote=None):
    return any(
        agent["pane_id"] == pane_id and agent["agent"] == "omp" and agent.get("remote") == remote
        for agent in get_all_agents()
    )


def move_question_cursor(pane_id, question, target_index, remote=None):
    selected_index = question["selected_index"]
    direction = "Down" if target_index >= selected_index else "Up"
    keys = [direction] * abs(target_index - selected_index)
    return not keys or _mutate_herdr("pane", "send-keys", pane_id, *keys, remote=remote)


def toggle_checkbox_option(pane_id, option_label, remote=None):
    """Flip one row of a numbered checkbox menu by pressing its digit.

    The digit is read off the row rather than counted from the client's list, because the two
    disagree the moment a menu holds a row the client was not given -- "Chat about this" carries
    no checkbox and is not an option, but it does carry a number.
    """
    content = question_screen(pane_id, remote=remote)
    # While the input has focus every digit lands in it as a CHARACTER instead of toggling
    # anything, so refuse rather than type into the reader's answer. The test is focus, not
    # custom_editor_active: that one goes true as soon as the free-text row is TICKED, which
    # would have refused every toggle on the menu for the rest of the question.
    if checkbox_field_focused(content):
        return False
    row = next(
        (
            row for row in detect_checkbox_options(content)
            if row["label"].casefold() == option_label.casefold()
        ),
        None,
    )
    if row is None:
        return False
    if row["label"].casefold() in QUESTION_FREE_TEXT_LABELS:
        # "Type something" is not an answer, it is a request for somewhere to type -- so this row
        # needs BOTH keys, in this order:
        #   the digit ticks its box, which is what makes the typed answer count. Measured: with
        #     the box left clear the row submitted as `[ ] and dark mode please`.
        #   the cursor walk opens the input. The digit alone leaves the reader with a lit button
        #     and no text box, and a Send the relay then refused outright.
        # Tick first, because a digit pressed while the input has focus is typed INTO it. The
        # cursor does not move on a digit press, so `content` still describes where it is.
        if not row["checked"] and not _mutate_herdr(
            "pane", "send-keys", pane_id, str(row["number"]), remote=remote
        ):
            return False
        return focus_menu_row(pane_id, content, row["number"], remote=remote)
    return _mutate_herdr("pane", "send-keys", pane_id, str(row["number"]), remote=remote)


def submit_checkbox_question(pane_id, remote=None):
    """Deliver a checkbox menu's answer: walk Right to the Submit tab, then press its number.

    Each question in a group is a tab and Submit is the tab past the last of them, so the walk
    is a loop rather than one keypress. The review screen is an ordinary numbered menu
    ("1. Submit answers", "2. Cancel") and its number is READ rather than assumed -- it is the
    one screen where a wrong digit answers Cancel and throws the reader's selection away.

    The checkbox list is what says we have not arrived yet. Checking for "submit" among the
    numbered labels alone is not enough: the question screen's own "Type something" row has the
    word Submit on the line beneath it, which detect_numbered_options glues onto that label
    whenever the options carry no descriptions -- and pressing its number would tick a box and
    open a text field instead of submitting anything.
    """
    for step in range(QUESTION_TAB_LIMIT):
        content = question_screen(pane_id, remote=remote) if step == 0 else read_pane(
            pane_id, remote=remote
        )
        if checkbox_field_focused(content):
            # Right inside the input moves the text caret, not the tab -- measured, submitting
            # from there simply failed. Step the cursor off the row first; Down, because the
            # free-text row is the last checkbox and Up would walk back into the options.
            if not _mutate_herdr("pane", "send-keys", pane_id, "Down", remote=remote):
                return False
            time.sleep(0.15)
            continue
        if any(INLINE_SUBMIT_RE.match(line) for line in content.splitlines()):
            # Down from the input lands here. Enter opens the review screen, which the next turn
            # of this loop answers; measured, it carried "Push, Watch, and dark mode please" --
            # the typed answer among the ticked ones.
            if not _mutate_herdr("pane", "send-keys", pane_id, "Enter", remote=remote):
                return False
            time.sleep(0.3)
            continue
        if not detect_checkbox_options(content):
            index = next(
                (
                    position
                    for position, label in enumerate(detect_numbered_options(content), start=1)
                    if "submit" in label.casefold()
                ),
                None,
            )
            if index is None:
                return False
            return _mutate_herdr("pane", "send-keys", pane_id, str(index), remote=remote)
        if not _mutate_herdr("pane", "send-keys", pane_id, "Right", remote=remote):
            return False
        time.sleep(0.15)
    return False


def toggle_question_option(pane_id, option_label, remote=None):
    if not pane_is_omp(pane_id, remote=remote):
        return toggle_checkbox_option(pane_id, option_label, remote=remote)
    question = detect_question(read_pane(pane_id, remote=remote))
    if not question or not question["multi"]:
        return False
    target_index = next((
        index
        for index, option in enumerate(question["options"])
        if option["label"].casefold() == option_label.casefold()
    ), None)
    if target_index is None or not move_question_cursor(pane_id, question, target_index, remote=remote):
        return False
    return _mutate_herdr("pane", "send-keys", pane_id, "Enter", remote=remote)


def submit_multi_question(pane_id, remote=None):
    if not pane_is_omp(pane_id, remote=remote):
        return submit_checkbox_question(pane_id, remote=remote)
    content = read_pane(pane_id, remote=remote)
    question = detect_question(content)
    if not question or not question["multi"]:
        return False
    done_index = next((
        index
        for index, option in enumerate(question["options"])
        if "Done selecting" in option["label"]
    ), None)
    if done_index is not None:
        if not move_question_cursor(pane_id, question, done_index, remote=remote):
            return False
        return _mutate_herdr("pane", "send-keys", pane_id, "Enter", remote=remote)
    if "Submit" in content and any(
        marker in content for marker in ("\uf14a", "\uf046", "\u2611", "[x]", "[X]")
    ):
        return _mutate_herdr("pane", "send-keys", pane_id, "Tab", "Enter", remote=remote)
    return False


def deliver_checkbox_free_text(pane_id, text, remote=None):
    """Type an answer into a checkbox menu's free-text row, focusing it first if need be.

    Text only lands in that row while the cursor is ON it (focus_menu_row says why), so a client
    that typed while the cursor sat on row 1 had its sentence applied to the menu as navigation.
    Focusing here rather than making the client orchestrate it means "type your answer and press
    Send" works from any state the menu happens to be in.
    """
    content = question_screen(pane_id, remote=remote)
    row = free_text_row(content)
    if row is None:
        return False
    if not row["cursor"]:
        if not row["checked"] and not _mutate_herdr(
            "pane", "send-keys", pane_id, str(row["number"]), remote=remote
        ):
            return False
        if not focus_menu_row(pane_id, content, row["number"], remote=remote):
            return False
        time.sleep(0.2)
    # Replace what is there, do not add to it. `pane send-text` appends, so a second Send
    # concatenated -- measured, "helo" then "XYZ" became "helo XYZ" -- which meant a typo made on
    # a phone could not be corrected at all: there is no cursor to put in that row from here, and
    # no way to see it except the mirror. Backspace does reach it (same measurement), so the row
    # is emptied first and Send means "this is my answer" rather than "append this".
    current = free_text_value(content)
    if current and not _mutate_herdr(
        "pane", "send-keys", pane_id, *(["Backspace"] * len(current)), remote=remote
    ):
        return False
    # No trailing Enter. Enter on this row TOGGLES its checkbox: measured, the answer went in as
    # `❯ 5. [✔] Type something` -> type -> Enter -> `❯ 5. [ ] and dark mode please`, which is the
    # text present and the option unselected. The text stays in the row until Submit takes it.
    return _mutate_herdr("pane", "send-text", pane_id, text, remote=remote)


def respond_to_question(pane_id, text, question, remote=None):
    options = question["options"]
    target_index = next(
        (index for index, option in enumerate(options) if option["label"].casefold() == text.casefold()),
        None,
    )
    custom_response = target_index is None
    if custom_response:
        target_index = next(
            (index for index, option in enumerate(options) if option["label"] == QUESTION_OTHER),
            None,
        )
    if target_index is None:
        return False

    selected_index = question["selected_index"]
    direction = "Down" if target_index >= selected_index else "Up"
    keys = [direction] * abs(target_index - selected_index) + ["Enter"]
    if not _mutate_herdr("pane", "send-keys", pane_id, *keys, remote=remote):
        return False
    if not custom_response:
        return True
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        editor_content = read_pane(pane_id, remote=remote)
        if "Enter your response:" in editor_content or (
            "Custom answer:" in editor_content and "submit" in editor_content.lower()
        ):
            break
        time.sleep(0.05)
    else:
        return False
    return _mutate_herdr("pane", "send-text", pane_id, text, remote=remote) and _mutate_herdr(
        "pane", "send-keys", pane_id, "Enter", remote=remote
    )


async def broadcast(msg):
    data = json.dumps(msg)
    dead = set()
    for ws in list(clients):
        try:
            await ws.send(data)
        except (ConnectionClosedError, ConnectionClosedOK):
            dead.add(ws)
        except Exception:
            dead.add(ws)
    if dead:
        log.debug("Removed %d dead client(s)", len(dead))
    clients.difference_update(dead)

async def rebroadcast_blocked(pane_id, remote=None):
    """Push the pane's question again, now, instead of waiting out the poll.

    A toggle changes one character on screen. The poll would carry it within POLL_INTERVAL, but
    for that whole window the only thing a client has to show is its own optimistic guess -- and
    if the toggle FAILED, no update is coming at all: the screen did not change, so the poll's
    fingerprint is identical and it broadcasts nothing. The button would sit there looking ticked
    for the rest of the question. Sending the real state straight back makes the card truthful
    within one round trip either way.

    last_blocked_prompts is updated here too, so _poll_once sees this state as already announced
    and does not re-fire the web push for it.
    """
    cached = agent_cache.get(pane_id, {})
    content = await asyncio.to_thread(read_pane, pane_id, remote=remote)
    message = blocked_message(
        pane_id,
        cached.get("agent", ""),
        cached.get("project", ""),
        cached.get("host", "local"),
        content,
    )
    message["update"] = True
    last_blocked_prompts[pane_id] = (
        message["prompt_id"], tuple(message["selected_options"]), message["prompt"],
    )
    await broadcast(message)


async def send_current_snapshot(ws):
    await ws.send(json.dumps(await asyncio.to_thread(sessions_message)))
    agents, shells = await asyncio.to_thread(get_all_panes)
    # A pane the poll has already found to be sitting on a question (see probe_idle_questions)
    # is promoted here too, from the flag rather than by reading again. Without this a client
    # gets the raw herdr status on connect -- `done` for the very pane that is waiting on it --
    # and no card until something else changes, which for a question sitting still is never.
    for a in agents:
        if question_panes.get((a.get("host", "local"), a["pane_id"])):
            a["status"] = "blocked"
    update_pane_maps(agents, shells)
    # Force the hierarchy read: a client that just connected has no chip strip at all, and
    # waiting out the slow cadence would show it agents filed under ids for a few seconds.
    spaces = await asyncio.to_thread(refresh_spaces, force=True)
    await ws.send(json.dumps(
        {"type": "agents", "agents": agents, "spaces": spaces, "panes": shells,
         **upload_advert()}))
    for agent in agents:
        if agent["status"] != "blocked":
            continue
        content = await asyncio.to_thread(read_pane, agent["pane_id"], remote=agent.get("remote"))
        await ws.send(json.dumps(blocked_message(
            agent["pane_id"],
            agent["agent"],
            agent["project"],
            agent.get("host", "local"),
            content,
        )))


_poll_wakeup = None


def request_poll_wakeup():
    if _poll_wakeup is not None:
        _poll_wakeup.set()


async def hc_event_loop():
    """Follow local `hc events --json` so OSC 7501 status changes wake `poll_loop` immediately."""
    if BACKEND_MODE == "herdr":
        return
    while True:
        if BACKEND_MODE != "hc" and _host_backend.get("local") != "hc":
            await asyncio.sleep(POLL_INTERVAL)
            continue
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                HC_BIN, "events", "--json",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            assert proc.stdout is not None
            while True:
                raw_line = await proc.stdout.readline()
                if not raw_line:
                    break
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(event, dict):
                    continue
                # Skip initial SubscribeResult (`terminals` + `seq`) and periodic heartbeats.
                if "terminals" in event or event.get("method") == "heartbeat" or event.get("kind") == "heartbeat":
                    continue
                hc_backend.clear_cache("local")
                request_poll_wakeup()
        except asyncio.CancelledError:
            if proc is not None and proc.returncode is None:
                proc.terminate()
                await proc.wait()
            raise
        except Exception as exc:
            log.debug("hc events stream ended (%s); retrying", exc)
        finally:
            if proc is not None and proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2)
                except asyncio.TimeoutError:
                    proc.kill()
        await asyncio.sleep(5)


async def poll_loop():
    global _poll_wakeup
    _poll_wakeup = asyncio.Event()
    cycle = 0
    while True:
        try:
            await _poll_once()
            if cycle % SESSION_REFRESH_EVERY == 0:
                await broadcast_sessions()
        except Exception:
            log.exception("poll cycle failed; retrying")
        cycle += 1
        try:
            await asyncio.wait_for(_poll_wakeup.wait(), timeout=POLL_INTERVAL)
            _poll_wakeup.clear()
        except asyncio.TimeoutError:
            pass


def probe_idle_questions(agents):
    """Screens of the idle panes that are really waiting on a question, as {(host, pane_id): text}.

    One herdr read per pane it decides to look at, so it runs in a worker thread and looks at as
    few as it can: a pane whose status has just changed (an agent that stops working is exactly
    when a question appears), one already known to be holding a question, and otherwise the whole
    idle set once every QUESTION_PROBE_INTERVAL ticks, for panes that were already waiting before
    this relay started. A pane herdr already calls blocked is left alone -- the branch below
    handles it -- and a working pane cannot be waiting on anything.

    The screens come back with the answer so the caller can promote and then render from one
    read rather than two.
    """
    global _question_probe_tick
    if not QUESTION_PROBE:
        return {}
    _question_probe_tick += 1
    sweep = _question_probe_tick % QUESTION_PROBE_INTERVAL == 0
    found = {}
    live = set()
    for a in agents:
        key = (a.get("host", "local"), a["pane_id"])
        live.add(key)
        status = a.get("status", "")
        changed = question_probe_status.get(key) != status
        question_probe_status[key] = status
        if status in QUESTION_PROBE_SKIP_STATUSES:
            question_panes.pop(key, None)
            continue
        if not (changed or question_panes.get(key) or sweep):
            continue
        content = read_pane(a["pane_id"], remote=a.get("remote"))
        if pane_awaiting_answer(content):
            question_panes[key] = True
            found[key] = content
        else:
            question_panes.pop(key, None)
    for key in set(question_panes) | set(question_probe_status):
        if key not in live:
            question_panes.pop(key, None)
            question_probe_status.pop(key, None)
    return found


async def _poll_once():
        global _upload_expired_at, _upload_spool_cleared
        gen = POLL_GENERATION
        if UPLOADS_ENABLED and not _upload_spool_cleared:
            # Before get_all_panes, while known_panes is still empty and no upload can start.
            _upload_spool_cleared = True
            await asyncio.to_thread(clear_upload_spool)
        agents, shells = await asyncio.to_thread(get_all_panes)
        # Before update_pane_maps and before the snapshot, so the activity ledger, the clients and
        # the blocked branch below all see one status for the pane rather than three.
        probed = await asyncio.to_thread(probe_idle_questions, agents)
        for a in agents:
            if (a.get("host", "local"), a["pane_id"]) in probed:
                a["status"] = "blocked"
        update_pane_maps(agents, shells)
        # Always broadcast (even empty list) so clients stay in sync
        spaces = await asyncio.to_thread(refresh_spaces)
        await broadcast(
            {"type": "agents", "agents": agents, "spaces": spaces, "panes": shells,
             **upload_advert()})
        if gen != POLL_GENERATION:
            return          # a switch landed; this snapshot is stale
        for a in agents:
            pid, status = a["pane_id"], a["status"]
            if status == "blocked":
                # The probe has already read a promoted pane; reading it again here would double
                # the cost of the one case this exists for.
                content = probed.get((a.get("host", "local"), pid))
                if content is None:
                    content = await asyncio.to_thread(read_pane, pid, remote=a.get("remote"))
                message = blocked_message(
                    pid,
                    a["agent"],
                    a["project"],
                    a.get("host", "local"),
                    content,
                )
                fingerprint = (
                    message["prompt_id"],
                    tuple(message["selected_options"]),
                    message["prompt"],
                )
                previous = last_blocked_prompts.get(pid)
                if previous != fingerprint:
                    # A blocked pane whose TUI animates (spinners, elapsed timers) repaints
                    # its captured content every poll, so question_prompt_id -- and this
                    # fingerprint -- churn even though the pane is sitting on one prompt. The
                    # old `previous[0] == prompt_id` test then read every churn as a brand-new
                    # prompt (update=False) and re-fired the notification. Any re-broadcast for
                    # a pane still in the same blocked streak is an update: `previous` is
                    # cleared the moment the pane leaves `blocked` (see the else branch), so
                    # `previous is not None` means "already announced this block".
                    message["update"] = previous is not None
                    last_blocked_prompts[pid] = fingerprint
                    log.info("Blocked (poll) pane=%s update=%s", pid, message["update"])
                    await broadcast(message)
                    # Clients still need every re-broadcast (the prompt_id they must echo back
                    # to approve moves with the content), but the notification is one-shot.
                    if not message["update"]:
                        await send_web_push(
                            title=f"\U0001f411 {a['project']} blocked",
                            body=content[:120],
                            url=f"/?pane={pid}",
                        )
                    if gen != POLL_GENERATION:
                        return
            else:
                # No clear push. A subscription is taken out with userVisibleOnly: true, which
                # is a contract: every push it carries must end in a notification the reader can
                # see. A clear deliberately shows nothing -- it closes the stale prompt and
                # returns -- so each one is a broken promise, and Safari answers a run of them by
                # retiring the subscription outright. Which is invisible from here: the browser's
                # own getSubscription() starts returning null (the toggle reads Disabled) while
                # APNs goes on answering 201 for the retired token, so the relay logs deliveries
                # to a handset that is no longer listening. Measured on this host: four silent
                # clears, then every later push -- notifications included -- stopped waking the
                # service worker, with 201 on every one.
                #
                # The stale notification is not left forever. It carries tag "herdr-blocked", so
                # the next block replaces it in place, and tapping it closes it. That is a far
                # smaller cost than losing the channel.
                last_blocked_prompts.pop(pid, None)
            last_statuses[pid] = status
        # Last, so no SSH call here delays the snapshot or a blocked prompt, and behind every
        # generation check above: a poll a session_switch overtook returns before it gets here.
        # The hour is claimed only here, so an overtaken first poll still leaves the forced sweep
        # and the TTL run to the next one.
        if UPLOADS_ENABLED and gen == POLL_GENERATION:
            now = time.monotonic()
            upload_hourly = (_upload_expired_at is None
                             or now - _upload_expired_at >= UPLOAD_EXPIRE_INTERVAL)
            if upload_hourly:
                _upload_expired_at = now
            await asyncio.to_thread(sweep_ended_uploads, force=upload_hourly)
            if upload_hourly:
                await asyncio.to_thread(expire_uploads)
async def event_push():
    while True:
        event = await event_queue.get()
        # Last gate before an event's ids are cached and broadcast. Every producer checks too,
        # but they are three (UDP, HTTP `?d=`, WebSocket) and this is the one place all three
        # meet -- a fourth would otherwise arrive unguarded.
        if not event_ids_are_safe(event):
            continue
        gen = POLL_GENERATION
        pane_id = event.get("pane_id", "")
        update = None
        if pane_id and event.get("type") == "agent_event":
            update = complete_agent_update_message(
                event,
                current=agent_cache.get(pane_id),
                local_hostname=socket.gethostname(),
            )
            if update is None:
                continue
        agent_data = update["agent"] if update else event
        status = agent_data.get("status", "")
        host = agent_data.get("host", "local")
        event_remote = pane_remote_map.get(pane_id)

        if pane_id and event.get("type") == "agent_event":
            agents, shells = await asyncio.to_thread(get_all_panes)
            if status == "blocked" and not any(
                agent["pane_id"] == pane_id for agent in agents
            ):
                agents.append({
                    "pane_id": pane_id,
                    "agent": agent_data.get("agent", ""),
                    "status": status,
                    "cwd": agent_data.get("cwd", ""),
                    "project": agent_data.get("project", ""),
                    "host": host,
                    "remote": event_remote,
                })
            update_pane_maps(agents, shells)
            await broadcast({"type": "agents", "agents": agents, "panes": shells})
            if gen != POLL_GENERATION:
                continue        # a switch landed; this event is stale
            agent_cache[pane_id] = {**agent_cache.get(pane_id, {}), **agent_data}
            if status != "blocked":
                await broadcast(update)

        if status == "blocked" and pane_id:
            remote = pane_remote_map.get(pane_id)
            if remote or host == "local":
                content = await asyncio.to_thread(read_pane, pane_id, remote=remote)
            else:
                content = event.get("prompt", "Agent is blocked")
            message = blocked_message(
                pane_id,
                agent_data.get("agent", ""),
                agent_data.get("project", ""),
                host,
                content or agent_data.get("prompt", "Agent is blocked"),
            )
            # Unreachable with a mismatch today: whichever branch got here
            # did so with no await since the last gen check (the "agents"
            # broadcast above already `continue`s on staleness before this
            # point, and read_pane/blocked_message are synchronous), so gen
            # cannot have changed. Kept as a guard for a future refactor
            # that inserts an await between this check and the writes below.
            if gen != POLL_GENERATION:
                continue        # a switch landed; this event is stale
            # A block announced here is a block the poll will never announce. This path claims
            # last_blocked_prompts, and _poll_once reads that same dict to decide whether a
            # blocked pane is new -- so once the event has landed, the poll sees `previous is
            # not None`, calls it an update and skips the notification, while an unchanged
            # fingerprint stops it before even that. Either way send_web_push never ran, and
            # since the plugin's event beats the poll whenever it fires at all, the
            # notification was lost exactly when the fast path worked. Push here, on the same
            # one-shot rule the poll uses: announce a new block, stay quiet for a re-broadcast.
            previous = last_blocked_prompts.get(pane_id)
            message["update"] = previous is not None
            last_blocked_prompts[pane_id] = (
                message["prompt_id"],
                tuple(message["selected_options"]),
                message["prompt"],
            )
            log.info("Blocked (event) pane=%s update=%s", pane_id, message["update"])
            await broadcast(message)
            if not message["update"]:
                await send_web_push(
                    title=f"\U0001f411 {agent_data.get('project', '')} blocked",
                    body=(content or agent_data.get("prompt", ""))[:120],
                    url=f"/?pane={pane_id}",
                )


WEB_DIR = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web"))

# What the relay serves out of web/, keyed by extension: (content type, Cache-Control).
#
# The split is the interesting half. A font or a raster never changes without changing its name,
# so a year of immutable caching is free. The stylesheet and the scripts DO change under a fixed
# name on every deploy, and the previous table gave the one file it held -- a font -- that same
# year. Handing it to app.css would have pinned every returning browser to whatever JavaScript it
# saw first, with no way to invalidate short of renaming the files.
#
# `.html` is deliberately absent: index.html is served further up, behind the token when one is
# configured, and adding it here would quietly turn the auth exemption below into a way past it.
WEB_ASSET_TYPES = {
    ".css": ("text/css; charset=utf-8", "no-cache"),
    ".js": ("text/javascript; charset=utf-8", "no-cache"),
    ".webmanifest": ("application/manifest+json", "no-cache"),
    ".svg": ("image/svg+xml", "public, max-age=31536000, immutable"),
    ".png": ("image/png", "public, max-age=31536000, immutable"),
    ".woff2": ("font/woff2", "public, max-age=31536000, immutable"),
    ".txt": ("text/plain; charset=utf-8", "public, max-age=31536000, immutable"),
}


def web_asset(request_path):
    """(absolute path, content type, cache policy) for a static file under web/, or None.

    Replaces a hand-maintained `path -> (filename, mime)` table, which was a standing bug rather
    than a list: every file committed to web/ is public on Cloudflare Pages immediately, but over
    the relay it 404s until someone remembers two more lines in two different places -- so a
    missing asset only ever showed up for the people on a tunnel, which is the half nobody tests.
    Splitting the app into modules would have made that table grow a line per file.

    Cannot be talked out of web/. Every segment has to be a plain name, which rejects "", ".",
    ".." and anything carrying a separator -- and the server has already percent-decoded, so that
    covers the %2e%2e spellings too. The resolved path is then checked to still be inside web/,
    which is what catches a symlink pointing out of the tree.
    """
    if not isinstance(request_path, str) or not request_path.startswith("/"):
        return None
    segments = request_path[1:].split("/")
    separators = {os.sep, os.altsep} - {None}
    for segment in segments:
        if segment in ("", ".", "..") or any(sep in segment for sep in separators):
            return None
    entry = WEB_ASSET_TYPES.get(os.path.splitext(segments[-1])[1].lower())
    if entry is None:
        return None
    resolved = os.path.realpath(os.path.join(WEB_DIR, *segments))
    if resolved != WEB_DIR and not resolved.startswith(WEB_DIR + os.sep):
        return None
    if not os.path.isfile(resolved):
        return None
    content_type, cache_control = entry
    return resolved, content_type, cache_control


async def process_request(connection, request):
    """Handle HTTP POST on the same port as WebSocket."""
    from websockets.http11 import Response
    from websockets.datastructures import Headers

    import urllib.parse as _urlparse

    public_paths = {"/sw.js", "/api/vapid-public-key"}
    raw_path = request.path or "/"
    request_path, has_qs, qs = raw_path.partition("?")
    query_params = _urlparse.parse_qs(qs) if has_qs else {}
    has_event_push = "d" in query_params

    # Read the upgrade header before anything is exempted from the token. A WebSocket handshake is
    # not a file fetch, whatever path it names: with the exemption checked first, a socket opened
    # on `/app.css` skipped the token entirely and landed on the command surface, which can type
    # into every pane. The path a socket names is otherwise unused.
    upgrade = None
    origin = None
    forwarded_proto = None
    for key, value in request.headers.raw_items():
        low = key.lower()
        if low == "upgrade":
            upgrade = value.lower()
        elif low == "origin":
            origin = value
        elif low == "x-forwarded-proto":
            forwarded_proto = value.split(",", 1)[0].strip().lower()
    is_handshake = upgrade == "websocket"

    # Token auth (if configured). Static assets under web/ are exempt because a browser fetches
    # the stylesheet, the scripts and the fonts before anything has authenticated, and the
    # service worker reads its notification icon with no session at all. index.html is NOT one of
    # them -- see web_asset -- so the app itself stays behind the token exactly as before.
    # An event push (`?d=...`) is never exempt, even when sent to a static path.
    exempt = (
        not is_handshake
        and not has_event_push
        and (request_path in public_paths or web_asset(request_path) is not None)
    )
    if AUTH_TOKEN and not exempt:
        token = None
        for key, value in request.headers.raw_items():
            if key.lower() == "authorization":
                token = value.replace("Bearer ", "")
        # Also check query param ?token=
        if not token and "token" in query_params:
            token = query_params["token"][0]
        # And the cookie the index response plants below. A PWA's manifest start_url is a bare
        # "/", so launching from the home screen arrives with no query token and 401s before a
        # line of JS runs -- localStorage cannot help, the document fetch precedes it.
        if not token:
            for key, value in request.headers.raw_items():
                if key.lower() != "cookie":
                    continue
                for part in value.split(";"):
                    name, _, val = part.strip().partition("=")
                    if name == "herdr_token":
                        token = val
        if not isinstance(token, str) or not hmac.compare_digest(token, AUTH_TOKEN):
            headers = Headers([("Content-Type", "text/plain")])
            return Response(401, "Unauthorized", headers, b"Invalid token\n")

    if is_handshake:
        # Validate origin to prevent drive-by attacks from malicious webpages
        if not trusted_websocket_origin(origin):
            log.warning("Rejected WebSocket from untrusted origin: %s", origin)
            headers = Headers([("Content-Type", "text/plain")])
            return Response(403, "Forbidden", headers, b"Untrusted WebSocket origin\n")
        return None  # proceed with WebSocket handshake

    # For CORS preflight
    if request.path and "OPTIONS" in str(request.headers):
        headers = Headers([
            ("Access-Control-Allow-Origin", "*"),
            ("Access-Control-Allow-Methods", "POST, OPTIONS"),
            ("Access-Control-Allow-Headers", "Content-Type"),
        ])
        return Response(204, "No Content", headers, b"")

    # ⚠ EVENT PUSH MUST BE HANDLED FIRST — ORDER IS LOAD-BEARING.
    # A pushed event arrives as `?d=<urlencoded json>` on ANY path.
    # The README shows POST to :8375 without naming a path, so `/` is common.
    # Every static route below `return`s, so if reached first the event is
    # dropped while caller still gets 200. Add new static routes BELOW, never above.
    if has_event_push:
        try:
            event = json.loads(query_params["d"][0])  # parse_qs already decodes
            # Checked before the queue, not after: a refused event must not cost a dequeue,
            # and the sender gets the same 200 either way (see below) so a prober learns
            # nothing from the difference.
            if event_ids_are_safe(event):
                event_queue.put_nowait(event)
                log.debug("push: received event type=%s", event.get("type", "unknown"))
        except Exception as e:
            log.warning("push: unparseable event payload (%d bytes): %s", len(query_params["d"][0]), e)
        headers = Headers([("Access-Control-Allow-Origin", "*")])
        return Response(200, "OK", headers, b"ok\n")

    # Serve web app for GET / or GET /index.html
    path = (request.path or "/").split("?")[0]
    if path in ("/", "/index.html"):
        web_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")
        index_path = os.path.join(web_dir, "index.html")
        if os.path.isfile(index_path):
            with open(index_path, "rb") as f:
                body = f.read()
            fields = [
                ("Content-Type", "text/html; charset=utf-8"),
                ("Cache-Control", "no-cache"),
                # This page holds the relay token, which is shell-adjacent access to the host, so
                # it runs no script from anywhere else. 'unsafe-inline' is unavoidable while the
                # app keeps its inline <script> blocks and style attributes -- it does not stop
                # injected inline script, but it does stop every external script origin, which is
                # the exposure that matters for a page carrying that token. connect-src stays
                # open to http: and https: because the app can switch to another relay and then
                # fetches that relay's /api/vapid-public-key.
                ("Content-Security-Policy", WEB_APP_CSP),
            ]
            if AUTH_TOKEN:
                # Getting here means this request already authenticated, so plant the token for
                # the tokenless loads that follow -- the PWA launch, and any bare bookmark.
                cookie_secure = "; Secure" if forwarded_proto == "https" else ""
                fields.append(("Set-Cookie",
                               f"herdr_token={AUTH_TOKEN}; Path=/; Max-Age=31536000;"
                               f" HttpOnly; SameSite=Lax{cookie_secure}"))
            return Response(200, "OK", Headers(fields), body)

    # Serve service worker
    if path == "/sw.js":
        web_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")
        sw_path = os.path.join(web_dir, "sw.js")
        if os.path.isfile(sw_path):
            with open(sw_path, "rb") as f:
                body = f.read()
            headers = Headers([
                ("Content-Type", "application/javascript"),
                ("Cache-Control", "no-cache"),
                ("Service-Worker-Allowed", "/"),
            ])
            return Response(200, "OK", headers, body)

    # Serve VAPID public key
    if path == "/api/vapid-public-key":
        body = json.dumps({"publicKey": VAPID_PUBLIC_KEY}).encode()
        headers = Headers([
            ("Content-Type", "application/json"),
            ("Access-Control-Allow-Origin", "*"),
        ])
        return Response(200, "OK", headers, body)

    # Serve logo.svg
    if path == "/logo.svg":
        web_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web")
        svg_path = os.path.join(web_dir, "logo.svg")
        if os.path.isfile(svg_path):
            with open(svg_path, "rb") as f:
                body = f.read()
            headers = Headers([("Content-Type", "image/svg+xml")])
            return Response(200, "OK", headers, body)

    asset = web_asset(path)
    if asset:
        asset_path, content_type, cache_control = asset
        with open(asset_path, "rb") as f:
            body = f.read()
        headers = Headers([
            ("Content-Type", content_type),
            ("Cache-Control", cache_control),
        ])
        return Response(200, "OK", headers, body)

    # Fallback for unmatched paths
    headers = Headers([("Access-Control-Allow-Origin", "*")])
    return Response(404, "Not Found", headers, b"not found\n")


# --- Uploads: a file from a client, onto the agent's machine ---
#
# The client sends `upload_start`, then one `upload_chunk` at a time, each only after the ack for
# the one before, then `upload_end`. A connection holds at most one upload, kept in a per-connection
# slot rather than a module-wide table, so no client can name -- or cancel -- another's upload.
# Every refusal is an `upload_result` with `ok: false` and a short `error` the web app shows as it
# is, so the text never carries a local path or an exception's own words; those go to the log.


def create_upload_spool():
    """BLOCKING. mkstemp makes the file 0600, so a partial upload is never readable by others."""
    os.makedirs(UPLOAD_SPOOL_DIR, mode=0o700, exist_ok=True)
    fd, path = tempfile.mkstemp(dir=UPLOAD_SPOOL_DIR, suffix=".part")
    os.close(fd)
    return path


def append_upload_spool(path, data):
    """BLOCKING. Opened without O_CREAT, so a spool file that went missing fails the chunk.

    A second relay sharing HERDR_LOG_DIR empties the spool when it starts. With "ab" the next chunk
    would create the file again, and the later chunks alone would land as the whole file.
    O_BINARY exists on Windows only. Without it each \\n lands as \\r\\n and fails the size check.
    """
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0))
    with os.fdopen(fd, "ab") as spool:
        spool.write(data)


def spool_size(path):
    """BLOCKING. The spool's size on disk, or None when it is gone."""
    try:
        return os.path.getsize(path)
    except OSError:
        return None


def delete_upload_spool(path):
    """BLOCKING. Already gone is fine: placing a local file consumes its spool."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def decode_upload_chunk(value):
    """The chunk's bytes, or None. `validate` refuses stray characters rather than skipping them,
    which would silently shorten the file."""
    if not isinstance(value, str):
        return None
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None


def upload_limit_text():
    mib = 1024 * 1024
    if UPLOAD_MAX_BYTES >= mib and UPLOAD_MAX_BYTES % mib == 0:
        return f"{UPLOAD_MAX_BYTES // mib} MiB"
    return f"{UPLOAD_MAX_BYTES}-byte"


def upload_result(upload_id, ok, **fields):
    """An `upload_result`. The id is echoed only when it is a string, so a refusal of a malformed
    one still reaches the client without the relay sending back whatever object it was given."""
    message = {"type": "upload_result"}
    if isinstance(upload_id, str):
        message["upload_id"] = upload_id
    message["ok"] = ok
    message.update(fields)
    return json.dumps(message)


def pause_upload_timer(upload):
    """Stop the idle clock while a message for this upload is being handled.

    Bumping `armed` matters as much as the cancel: a timer that fired an instant ago has already
    scheduled its drop, and the stale count is what tells that drop to stand down.
    """
    upload["armed"] += 1
    if upload["timer"] is not None:
        upload["timer"].cancel()
        upload["timer"] = None


def arm_upload_timer(ws, slot, upload):
    pause_upload_timer(upload)
    upload["timer"] = asyncio.get_running_loop().call_later(
        UPLOAD_IDLE_SECONDS, _upload_went_idle, ws, slot, upload, upload["armed"])


def _upload_went_idle(ws, slot, upload, armed):
    """Runs on the loop from call_later, so it only schedules: the drop deletes a file, and that
    goes through a worker thread like every other blocking call."""
    task = asyncio.ensure_future(expire_upload(ws, slot, upload, armed))
    _upload_tasks.add(task)
    task.add_done_callback(_upload_tasks.discard)


async def expire_upload(ws, slot, upload, armed):
    if slot["upload"] is not upload or upload["armed"] != armed:
        return
    log.info("Upload %s timed out after %ss without a chunk", upload["id"], UPLOAD_IDLE_SECONDS)
    await drop_upload(slot)
    try:
        await ws.send(upload_result(upload["id"], False, error="upload timed out"))
    except (ConnectionClosedError, ConnectionClosedOK):
        pass


async def drop_upload(slot):
    """Forget the connection's open upload, if any, and delete its spool."""
    upload = slot["upload"]
    if upload is None:
        return
    slot["upload"] = None
    pause_upload_timer(upload)
    await asyncio.to_thread(delete_upload_spool, upload["spool"])


async def refuse_upload(ws, slot, upload_id, error):
    """Refuse one upload message. The refusal ends the upload it names and only that one: a stray
    message for another id must not cost the reader the file that is still on its way."""
    upload = slot["upload"]
    if upload is not None and upload["id"] == upload_id:
        await drop_upload(slot)
    await ws.send(upload_result(upload_id, False, error=error))


def upload_start_error(slot, msg):
    """Why this `upload_start` cannot begin, or None."""
    pane_id, size = msg.get("pane_id"), msg.get("size")
    if not UPLOADS_ENABLED:
        return "uploads are turned off on this relay"
    if not uploads.valid_upload_id(msg.get("upload_id")):
        return "invalid upload_id"
    if slot["upload"] is not None:
        return "another upload is in progress"
    if not isinstance(pane_id, str) or pane_id not in known_panes:
        return f"unknown pane {pane_id}"
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        return "invalid size"
    if size > UPLOAD_MAX_BYTES:
        return f"file is over the {upload_limit_text()} limit"
    return None


async def start_upload(ws, slot, msg):
    upload_id = msg.get("upload_id")
    error = upload_start_error(slot, msg)
    if error:
        await refuse_upload(ws, slot, upload_id, error)
        return
    try:
        spool = await asyncio.to_thread(create_upload_spool)
    except OSError as exc:
        log.warning("Upload %s: could not create a spool file: %s", upload_id, exc)
        await refuse_upload(ws, slot, upload_id, "could not start the upload")
        return
    upload = {
        "id": upload_id, "pane_id": msg["pane_id"], "name": msg.get("name"),
        "size": msg["size"], "received": 0, "seq": 0, "spool": spool,
        "timer": None, "armed": 0,
    }
    slot["upload"] = upload
    arm_upload_timer(ws, slot, upload)
    await ws.send(json.dumps({"type": "upload_ack", "upload_id": upload_id, "received": 0}))


def upload_chunk_error(upload, msg, data):
    """Why this chunk cannot be appended, or None."""
    seq = msg.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq != upload["seq"]:
        return "chunk out of order"
    if data is None:
        return "invalid chunk data"
    if len(data) > uploads.CHUNK_BYTES:
        return "chunk too large"
    if upload["received"] + len(data) > upload["size"]:
        return "more bytes than declared"
    return None


async def append_upload_chunk(ws, slot, msg):
    upload_id = msg.get("upload_id")
    upload = slot["upload"]
    if upload is None or upload["id"] != upload_id:
        await refuse_upload(ws, slot, upload_id, "no such upload")
        return
    pause_upload_timer(upload)
    data = decode_upload_chunk(msg.get("data"))
    error = upload_chunk_error(upload, msg, data)
    if error:
        await refuse_upload(ws, slot, upload_id, error)
        return
    try:
        await asyncio.to_thread(append_upload_spool, upload["spool"], data)
    except OSError as exc:
        log.warning("Upload %s: could not write to the spool: %s", upload_id, exc)
        await refuse_upload(ws, slot, upload_id, "could not write the upload")
        return
    upload["received"] += len(data)
    upload["seq"] += 1
    arm_upload_timer(ws, slot, upload)
    await ws.send(json.dumps(
        {"type": "upload_ack", "upload_id": upload_id, "received": upload["received"]}))


async def finish_upload(ws, slot, msg, ip, device):
    upload_id = msg.get("upload_id")
    upload = slot["upload"]
    if upload is None or upload["id"] != upload_id:
        await refuse_upload(ws, slot, upload_id, "no such upload")
        return
    pause_upload_timer(upload)
    pane_id = upload["pane_id"]
    if upload["received"] != upload["size"]:
        await refuse_upload(ws, slot, upload_id, "upload incomplete")
        return
    # The count above is what this relay sent to the spool, not what is in it. A spool another
    # relay deleted, or changed, between chunks must not be stored as the whole file.
    on_disk = await asyncio.to_thread(spool_size, upload["spool"])
    if on_disk != upload["size"]:
        log.warning("Upload %s: spool holds %s bytes, %d declared", upload_id, on_disk, upload["size"])
        await refuse_upload(ws, slot, upload_id, "upload incomplete")
        return
    # Checked again because the pane may have closed while the chunks were arriving, and a file
    # placed for a pane that is gone would sit in a folder no sweep ties to a live session.
    if pane_id not in known_panes:
        await refuse_upload(ws, slot, upload_id, f"pane {pane_id} is gone")
        return
    try:
        # Queued rather than refused: the client has already sent the bytes, and the wait is the
        # one ahead of it finishing. The idle timer is paused above, so waiting cannot drop it.
        async with _upload_store_slots:
            path = await asyncio.to_thread(store_upload, upload["spool"], pane_id, upload["name"])
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        log.warning("Upload %s for pane %s failed: %s", upload_id, pane_id, exc)
        await refuse_upload(ws, slot, upload_id, "could not store the file")
        return
    slot["upload"] = None
    clean = uploads.clean_name(upload["name"])
    log.info("Upload from %s (%s): pane=%s name=%r size=%d path=%r",
             ip, device, pane_id, clean, upload["size"], path)
    # Path first, and no separate name: audit() keeps 120 characters of the detail, the clean name
    # is already the end of the path, and behind it an ordinary screenshot's path was cut off.
    audit("upload", ip, device, pane_id, f"path={path!r} size={upload['size']}")
    await ws.send(upload_result(upload_id, True, path=path))


async def cancel_upload(slot, msg):
    """No reply: the client has already given up on this file, and an unknown id is one it gave
    up on before the relay heard of it."""
    upload = slot["upload"]
    if upload is not None and upload["id"] == msg.get("upload_id"):
        await drop_upload(slot)


async def handle_client(ws):
    remote_addr = ws.remote_address
    ip = remote_addr[0] if remote_addr else "unknown"
    ua = ws.request.headers.get("User-Agent", "unknown") if ws.request else "unknown"
    origin = ws.request.headers.get("Origin", "") if ws.request else ""
    command_connection = (
        ws.request.headers.get("X-Herdr-Remote-Command") == "1"
        if ws.request
        else False
    )

    device = "unknown"
    ua_lower = ua.lower()
    if "iphone" in ua_lower or "ipad" in ua_lower:
        device = "iOS"
    elif "android" in ua_lower:
        device = "Android"
    elif "macintosh" in ua_lower or "mac os" in ua_lower:
        device = "macOS"
    elif "windows" in ua_lower:
        device = "Windows"
    elif "linux" in ua_lower:
        device = "Linux"
    elif "telegram" in ua_lower or "bot" in ua_lower:
        device = "bot"
    elif "python" in ua_lower:
        device = "script"

    log.info("Client connected: ip=%s device=%s origin=%s", ip, device, origin or "-")
    clients.add(ws)
    connected_at = time.monotonic()
    upload_slot = {"upload": None}
    try:
        if not command_connection:
            await send_current_snapshot(ws)
        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            msg_type = msg.get("type")
            # One place, ahead of every handler, so a new one cannot forget to clear a pane's unread
            # state (see SEEN_ON). Ahead of validation too: a client that named a known pane did
            # look at it, whatever the rest of the message turns out to be.
            if msg_type in SEEN_ON:
                activity_note_seen(msg.get("pane_id", ""))
            if msg_type == "question_toggle":
                pane_id = msg["pane_id"]
                option = msg.get("option", "")
                # Every refusal on this path carries `scope` and `option`. A client ticks the
                # button the moment it is tapped -- it has to, a round trip is too long to leave
                # a control dead -- so a refusal it cannot attribute leaves that tick standing
                # over a pane where nothing happened, which is worse than a slow button: the
                # reader submits an answer believing an option is in it.
                def toggle_error(message):
                    return json.dumps({
                        "type": "error", "message": message,
                        "scope": "question_toggle", "pane_id": pane_id, "option": option,
                    })

                if pane_id not in known_panes or not option:
                    await ws.send(toggle_error("invalid question option"))
                    continue
                remote = pane_remote_map.get(pane_id)
                if not await asyncio.to_thread(
                    prompt_matches, pane_id, msg.get("prompt_id", ""), remote=remote
                ):
                    await ws.send(toggle_error("question changed; refresh and try again"))
                    await rebroadcast_blocked(pane_id, remote=remote)
                    continue
                if not await asyncio.to_thread(toggle_question_option, pane_id, option, remote=remote):
                    await ws.send(toggle_error("question option toggle failed"))
                await rebroadcast_blocked(pane_id, remote=remote)
            elif msg_type == "question_submit":
                pane_id = msg["pane_id"]

                def submit_error(message):
                    return json.dumps({
                        "type": "error", "message": message,
                        "scope": "question_submit", "pane_id": pane_id,
                    })

                if pane_id not in known_panes:
                    await ws.send(submit_error("unknown pane_id"))
                    continue
                remote = pane_remote_map.get(pane_id)
                if not await asyncio.to_thread(
                    prompt_matches, pane_id, msg.get("prompt_id", ""), remote=remote
                ):
                    await ws.send(submit_error("question changed; refresh and try again"))
                    await rebroadcast_blocked(pane_id, remote=remote)
                    continue
                if not await asyncio.to_thread(submit_multi_question, pane_id, remote=remote):
                    await ws.send(submit_error("question submission failed"))
                    await rebroadcast_blocked(pane_id, remote=remote)
            elif msg_type == "respond":
                pane_id = msg["pane_id"]
                request_id = msg.get("request_id")

                def command_error(message):
                    # scope + pane_id let a client put the reader's text back in the box it
                    # cleared, instead of a refusal being a sound and nothing else.
                    response = {"type": "error", "message": message, "scope": "respond",
                                "pane_id": pane_id}
                    if request_id:
                        response["request_id"] = request_id
                    return response

                if pane_id not in known_panes:
                    await ws.send(json.dumps(command_error("unknown pane_id")))
                    continue
                text = msg.get("text", "").strip()
                if not text or len(text) > 1000:
                    await ws.send(json.dumps(command_error("response empty or too long")))
                    continue
                remote = pane_remote_map.get(pane_id)
                if pane_id in shell_pane_map:
                    # A shell pane has no question to detect, no approval options to match and no
                    # harness to refuse a bad answer: the text IS a command and Enter runs it.
                    # That is what HERDR_SHELL_PANES buys and why it is off by default. The
                    # question guard below would refuse every one of these, so it is skipped
                    # rather than tricked -- and the audit line says which kind of pane it was.
                    log.info("Shell command from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                    audit("respond_shell", ip, device, pane_id, f"text={text!r}")
                    delivered = await asyncio.to_thread(
                        _mutate_herdr, "pane", "send-text", pane_id, text, remote=remote
                    ) and await asyncio.to_thread(
                        _mutate_herdr, "pane", "send-keys", pane_id, "Enter", remote=remote
                    )
                    await ws.send(json.dumps(
                        {"type": "command_result", "command": "respond", "ok": bool(delivered),
                         **({"request_id": request_id} if request_id else {})}))
                    continue
                content = await asyncio.to_thread(read_pane, pane_id, remote=remote)
                if question_prompt_id(pane_id, content) != msg.get("prompt_id", ""):
                    log.warning("Response refused (stale prompt_id) from %s: pane=%s text=%r",
                                ip, pane_id, text)
                    await ws.send(json.dumps(command_error("prompt changed; refresh and try again")))
                    continue
                question = (
                    detect_question(content)
                    if await asyncio.to_thread(pane_is_omp, pane_id, remote=remote)
                    else None
                )
                menu_key = None if question else numbered_option_key(
                    text, detect_numbered_options(content)
                )
                # Typing into a checkbox menu is always the free-text row; see
                # deliver_checkbox_free_text. Checked after the numbered menu so a plain "1" on an
                # ordinary approval still goes out as a key press.
                checkbox_text = (
                    not question
                    and not menu_key
                    and bool(detect_checkbox_options(content))
                    and free_text_row_number(content) is not None
                )
                # Decided ONCE. The log line and the dispatch below used to evaluate this same
                # chain separately, so a change to one of them silently made the other lie about
                # where a reader's text had gone -- and it cost two extra screen scans.
                if question:
                    route = "question"
                elif menu_key and not custom_editor_active(content):
                    route = "menu"
                elif checkbox_text:
                    route = "checkbox-text"
                elif custom_editor_active(content) or text.lower() in SAFE_RESPONSES:
                    route = "text"
                else:
                    route = "refused"
                log.info("Response from %s (%s): pane=%s text=%r route=%s", ip, device, pane_id,
                         text, f"menu:{menu_key}" if route == "menu" else route)
                audit("respond", ip, device, pane_id, f"text={text!r}")
                if route == "question":
                    delivered = await asyncio.to_thread(
                        respond_to_question, pane_id, text, question, remote=remote
                    )
                elif route == "menu":
                    # A numbered menu takes a real key press. Pasting "1" (or "no") through the
                    # send-text branch below would not select anything -- the trailing Enter
                    # lands on whichever option is highlighted, which is "Yes".
                    delivered = await asyncio.to_thread(
                        _mutate_herdr, "pane", "send-keys", pane_id, menu_key, remote=remote
                    )
                elif route == "checkbox-text":
                    delivered = await asyncio.to_thread(
                        deliver_checkbox_free_text, pane_id, text, remote=remote
                    )
                elif route == "text":
                    delivered = await asyncio.to_thread(
                        _mutate_herdr, "pane", "send-text", pane_id, text, remote=remote
                    ) and await asyncio.to_thread(
                        _mutate_herdr, "pane", "send-keys", pane_id, "Enter", remote=remote
                    )
                else:
                    # The one branch that silently drops a reader's typed text. Saying so out
                    # loud is the difference between "the relay refused this" and "my message
                    # vanished": the client shows a toast the reader has usually scrolled past.
                    log.warning(
                        "Response refused (no question detected) from %s: pane=%s text=%r "
                        "numbered=%d editor=%s",
                        ip, pane_id, text, len(detect_numbered_options(content)),
                        custom_editor_active(content),
                    )
                    await ws.send(json.dumps({
                        **command_error("free-text response requires a detected question"),
                    }))
                    continue
                if not delivered:
                    log.warning("Response delivery failed from %s: pane=%s text=%r", ip, pane_id, text)
                    await ws.send(json.dumps(command_error("response delivery failed")))
                    continue
                response = {"type": "command_result", "command": "respond", "ok": True}
                if request_id:
                    response["request_id"] = request_id
                await ws.send(json.dumps(response))
            elif msg_type == "session_switch":
                request_id = msg.get("request_id")
                # The allowlist read is one `herdr session list` per call -- an ssh round trip
                # for a remote -- so it goes to a worker thread. The mutation stays here: it
                # drains an asyncio.Queue and bumps POLL_GENERATION, neither safe off the loop.
                names = await asyncio.to_thread(session_switch_names, msg.get("host"))
                ok, err, changed = apply_session_switch(
                    msg.get("host"), msg.get("session"), ip, device, names=names
                )
                if not ok:
                    response = {"type": "error", "message": err}
                    if request_id:
                        response["request_id"] = request_id
                    await ws.send(json.dumps(response))
                else:
                    # A no-op switch (already-active selection) still acks,
                    # but must skip the broadcast and re-poll -- that's the
                    # expensive part `changed` exists to let us avoid.
                    if changed:
                        await broadcast_sessions()
                    if request_id:
                        await ws.send(json.dumps({
                            "type": "command_result",
                            "command": "session_switch",
                            "request_id": request_id,
                            "ok": True,
                        }))
                    if changed:
                        try:
                            await _poll_once()
                        except Exception:
                            log.exception("post-switch poll failed")
            elif msg_type == "agent_event":
                if event_ids_are_safe(msg):
                    event_queue.put_nowait(msg)
            elif msg_type == "read_pane":
                pane_id = msg["pane_id"]
                if pane_id not in known_panes:
                    await ws.send(json.dumps({"type": "error", "message": "unknown pane_id"}))
                    continue
                read_format = msg.get("format", "text")
                if read_format not in {"text", "ansi"}:
                    await ws.send(json.dumps({"type": "error", "message": "invalid pane read format"}))
                    continue
                # herdr clamps pane.read at ~1000 lines and does not say so (`truncated` stays
                # true either way): 999/1000/1500/5000 all came back with the same 1000 rows.
                # Asking for more only buys a bigger request, so refuse to pretend.
                try:
                    lines = max(1, min(int(msg.get("lines", 30)), MAX_READ_LINES))
                except (TypeError, ValueError):
                    await ws.send(json.dumps({"type": "error", "message": "invalid pane read lines"}))
                    continue
                # Clients pick the source: `visible` for a live mirror poll (free, viewport only),
                # `recent`/`recent-unwrapped` when the user explicitly asks for scrollback. Note
                # `recent` + text on an alt-screen agent pane is the multi-second harvest that
                # scrolls the operator's terminal (see PROMPT_READ_SOURCE) -- it is allowed here
                # because it is user-initiated, not because it is cheap.
                read_source = str(msg.get("source", "recent")).replace("_", "-")
                if read_source not in READ_SOURCES:
                    await ws.send(json.dumps({"type": "error", "message": "invalid pane read source"}))
                    continue
                remote = pane_remote_map.get(pane_id)
                content = await asyncio.to_thread(
                    run_herdr,
                    "pane", "read", pane_id, "--lines", str(lines), "--source", read_source,
                    "--format", read_format, remote=remote
                )
                reply = {"type": "pane_content", "pane_id": pane_id, "content": content}
                if msg.get("process"):
                    # One extra CLI call, so it is asked for rather than always sent: a client
                    # wants it when it OPENS a pane, not on every mirror refresh.
                    reply["process"] = await asyncio.to_thread(
                        pane_process, pane_id, remote=remote
                    )
                await ws.send(json.dumps(reply))
            elif msg_type == "get_history":
                pane_id = msg["pane_id"]
                if pane_id not in known_panes:
                    await ws.send(json.dumps({"type": "error", "message": "unknown pane_id"}))
                    continue
                # History comes from the agent's own transcript, not from the terminal: an agent
                # TUI runs on the alternate screen, so herdr kept no scrollback for it, and the
                # one read that does reach older rows costs ~31ms per line and scrolls the
                # operator's terminal. What used to stand here called `herdr agent history`, a
                # command that does not exist.
                #
                # The session uuid never crosses the wire in either direction: the client sends a
                # pane_id, the relay looks the ref up in pane_session_map (which it populates from
                # `pane list`), and transcript.history validates it before it touches a path.
                try:
                    limit = int(msg.get("limit", transcript.DEFAULT_LIMIT))
                except (TypeError, ValueError):
                    await ws.send(json.dumps({"type": "error", "message": "invalid history limit"}))
                    continue
                before = msg.get("before")
                if before is not None and not isinstance(before, str):
                    await ws.send(json.dumps({"type": "error", "message": "invalid history cursor"}))
                    continue
                remote = pane_remote_map.get(pane_id)
                pane = agent_cache.get(pane_id) or {}
                # Off the event loop: a cold read of the biggest transcript on this machine (33MB)
                # measured 0.29s, and a remote one is an SSH round trip. Neighbouring handlers
                # block the loop on their subprocess; this one is too slow to join them.
                body = await asyncio.to_thread(
                    transcript.history,
                    pane_session_map.get(pane_id),
                    remote=remote,
                    limit=limit,
                    before=before or None,
                    include_tools=bool(msg.get("include_tools")),
                    agent=pane.get("agent", ""),
                    ssh_args=SSH_BASE_ARGS,
                    remote_runner=transcript_ssh,
                    log=log,
                )
                await ws.send(json.dumps({"type": "history", "pane_id": pane_id, **body}))
            elif msg_type == "send_keys":
                pane_id = msg["pane_id"]
                request_id = msg.get("request_id")

                def command_error(message):
                    response = {"type": "error", "message": message}
                    if request_id:
                        response["request_id"] = request_id
                    return response

                if pane_id not in known_panes:
                    await ws.send(json.dumps(command_error("unknown pane_id")))
                    continue
                keys = msg.get("keys", [])
                if not isinstance(keys, list) or not keys:
                    log.warning("send_keys from %s (%s) has no key list: %.120r", ip, device, keys)
                    await ws.send(json.dumps(command_error("keys contain disallowed values")))
                    continue
                refused = [key for key in keys if not key_is_allowed(key)]
                if refused:
                    # Logged because the refusal is otherwise INVISIBLE: this branch returns above
                    # the `log.info` below, so a client sending a key this relay does not know
                    # left no trace at all -- which is exactly the case that needs diagnosing,
                    # since it is what a client newer than its relay looks like.
                    log.warning("send_keys from %s (%s) refused for pane %s: %.120r",
                                ip, device, pane_id, refused)
                    detail = ", ".join(str(key)[:24] for key in refused[:4])
                    await ws.send(json.dumps(
                        command_error(f"keys contain disallowed values: {detail}")))
                    continue
                remote = pane_remote_map.get(pane_id)
                content = await asyncio.to_thread(read_pane, pane_id, remote=remote)
                menu = detect_approval_options(content) or detect_numbered_options(content)
                digits = any(key.isdigit() for key in keys)
                if digits and (menu or msg.get("prompt_id") is not None):
                    # A digit aimed at a menu must echo the prompt_id of the menu on screen.
                    # If the client echoes one but no menu is visible any more, the menu was
                    # already answered (typically by the first of two taps) and the digit
                    # would land in the agent's input line instead -- refuse it the same way.
                    if not menu or question_prompt_id(pane_id, content) != msg.get("prompt_id", ""):
                        await ws.send(json.dumps(command_error("prompt changed; refresh and try again")))
                        continue
                log.info("Keys from %s (%s): pane=%s keys=%s", ip, device, pane_id, keys)
                audit("send_keys", ip, device, pane_id, f"keys={keys}")
                # Keys herdr's validator refuses (CSI_TILDE_KEYS / CSI_LETTER_KEYS) travel as raw
                # CSI bytes through `pane send-text`. Consecutive keys of one kind go out in a
                # single call, and the runs keep the order the client sent them -- a client that
                # queues [Escape, PageUp, Enter] gets those three in that order, not regrouped.
                runs = []
                for key in keys:
                    sequence = key_escape_sequence(key)
                    kind = "send-text" if sequence else "send-keys"
                    if runs and runs[-1][0] == kind:
                        runs[-1][1].append(sequence or key)
                    else:
                        runs.append((kind, [sequence or key]))
                failure = ""
                for kind, payload in runs:
                    # send-text takes ONE text argument, so a run of CSI keys is concatenated.
                    args = ["".join(payload)] if kind == "send-text" else payload
                    try:
                        result = await asyncio.to_thread(
                            run_herdr_result, "pane", kind, pane_id, *args, remote=remote
                        )
                    except Exception as exc:
                        failure = f"raised {exc}"
                    else:
                        if result.returncode != 0:
                            failure = f"exit {result.returncode}"
                    if failure:
                        log.warning("send_keys %s failed for pane %s: %s", kind, pane_id, failure)
                        break
                if failure:
                    await ws.send(json.dumps(command_error("send_keys command failed")))
                    continue
                response = {"type": "command_result", "command": "send_keys", "ok": True}
                if request_id:
                    response["request_id"] = request_id
                await ws.send(json.dumps(response))
            elif msg_type == "send_text":
                pane_id = msg["pane_id"]
                request_id = msg.get("request_id")

                def text_reply(payload):
                    return json.dumps({**payload, **({"request_id": request_id} if request_id else {})})

                def text_error(message):
                    return text_reply({"type": "error", "message": message, "scope": "send_text",
                                       "pane_id": pane_id})

                if pane_id not in known_panes:
                    await ws.send(text_error("unknown pane_id"))
                    continue
                text = msg.get("text", "")
                if not text or len(text) > 1000:
                    await ws.send(text_error("text empty or too long"))
                    continue
                remote = pane_remote_map.get(pane_id)
                log.info("Text from %s (%s): pane=%s text=%r", ip, device, pane_id, text)
                audit("send_text", ip, device, pane_id, f"text={text!r}")
                # The exit status used to be dropped here, so a send that never reached the pane
                # looked delivered from both ends: the log said "Text from", the client had
                # already cleared its box, and nothing arrived.
                try:
                    result = await asyncio.to_thread(
                        run_herdr_result, "pane", "send-text", pane_id, text, remote=remote
                    )
                    failure = "" if result.returncode == 0 else (
                        f"exit {result.returncode}: {(result.stderr or '').strip()[:200]}")
                except Exception as exc:
                    failure = f"raised {exc}"
                if failure:
                    log.warning("send_text failed for pane %s: %s", pane_id, failure)
                    await ws.send(text_error("text was not delivered"))
                    continue
                await ws.send(text_reply({"type": "command_result", "command": "send_text", "ok": True}))
            elif msg_type == "agent_prompt":
                # Use 'herdr agent prompt' for proper submission (works with Codex, Claude, etc.)
                request_id = msg.get("request_id")
                pane_id = msg["pane_id"]
                if pane_id not in known_panes:
                    response = {"type": "error", "message": "unknown pane_id"}
                    if request_id:
                        response["request_id"] = request_id
                    await ws.send(json.dumps(response))
                    continue
                text = msg.get("text", "")
                if not text or len(text) > 10000:
                    response = {"type": "error", "message": "text empty or too long"}
                    if request_id:
                        response["request_id"] = request_id
                    await ws.send(json.dumps(response))
                    continue
                remote = pane_remote_map.get(pane_id)
                log.info("Agent prompt from %s (%s): pane=%s text=%r", ip, device, pane_id, text[:100])
                audit("agent_prompt", ip, device, pane_id, f"text={text[:100]!r}")
                await asyncio.to_thread(run_herdr, "agent", "prompt", pane_id, text, remote=remote)
                response = {"type": "command_result", "command": "agent_prompt", "ok": True}
                if request_id:
                    response["request_id"] = request_id
                await ws.send(json.dumps(response))
            elif msg_type == "focus":
                # Move herdr's own focus. Which id the client sent says what to focus, so there is
                # no separate kind field: `agent focus` takes a pane, and herdr walks up to the
                # tab and workspace holding it. (A non-agent pane has no such command -- `pane
                # focus` only steps to a neighbour by direction -- so focusing a shell pane will
                # mean tab focus plus a walk when those panes are listed at all.)
                target_kind, ident = "", ""
                for kind, field in (("pane", "pane_id"), ("tab", "tab_id"), ("workspace", "workspace_id")):
                    if msg.get(field):
                        target_kind, ident = kind, msg[field]
                        break
                if not target_kind:
                    await ws.send(json.dumps({"type": "error", "message": "pane_id, tab_id or workspace_id required"}))
                    continue
                if target_kind == "pane":
                    if ident not in known_panes:
                        await ws.send(json.dumps({"type": "error", "message": "unknown pane_id"}))
                        continue
                    remote = pane_remote_map.get(ident)
                    shell = shell_pane_map.get(ident)
                    if shell is not None:
                        log.info("Focus from %s (%s): shell pane=%s", ip, device, ident)
                        audit("focus", ip, device, ident, f"shell pane={ident}")
                        moved = await asyncio.to_thread(
                            focus_shell_pane, ident, shell.get("tab_id", ""), remote=remote
                        )
                        mark_spaces_dirty()
                        await ws.send(json.dumps(
                            {"type": "command_result", "command": "focus", "ok": moved}))
                        continue
                    args = ("agent", "focus", ident)
                else:
                    ok, remote, error = resolve_space(target_kind, ident, msg.get("host", ""))
                    if not ok:
                        await ws.send(json.dumps({"type": "error", "message": error}))
                        continue
                    args = (target_kind, "focus", ident)
                log.info("Focus from %s (%s): %s=%s", ip, device, target_kind, ident)
                audit("focus", ip, device, ident if target_kind == "pane" else "", f"{target_kind}={ident}")
                moved = await asyncio.to_thread(
                    _mutate_herdr, *args, remote=remote
                )
                # Focus is the one mutation whose whole effect is in the hierarchy, so the next
                # broadcast has to carry it rather than wait out the slow cadence.
                mark_spaces_dirty()
                await ws.send(json.dumps({"type": "command_result", "command": "focus", "ok": moved}))
            elif msg_type == "create_tab":
                workspace_id = msg.get("workspace_id", "")
                ok, remote, error = resolve_space("workspace", workspace_id, msg.get("host", ""))
                if not ok:
                    await ws.send(json.dumps({"type": "error", "message": error}))
                    continue
                label = clean_label(msg.get("label", ""))
                log.info("Create tab from %s (%s): workspace=%s", ip, device, workspace_id)
                audit("create_tab", ip, device, "", f"workspace={workspace_id}")
                args = ["tab", "create", "--workspace", workspace_id, "--focus"]
                if label:
                    args += ["--label", label]
                created = await asyncio.to_thread(
                    _mutate_herdr, *args, remote=remote
                )
                mark_spaces_dirty()
                await ws.send(json.dumps({"type": "tab_created", "ok": created}))
            elif msg_type == "rename_tab":
                tab_id = msg.get("tab_id", "")
                ok, remote, error = resolve_space("tab", tab_id, msg.get("host", ""))
                if not ok:
                    await ws.send(json.dumps({"type": "error", "message": error}))
                    continue
                label = clean_label(msg.get("label", ""))
                if not label:
                    await ws.send(json.dumps({"type": "error", "message": f"label empty, leading dash, or over {MAX_LABEL_LEN} chars"}))
                    continue
                log.info("Rename tab from %s (%s): tab=%s label=%r", ip, device, tab_id, label)
                audit("rename_tab", ip, device, "", f"tab={tab_id} label={label!r}")
                renamed = await asyncio.to_thread(
                    _mutate_herdr, "tab", "rename", tab_id, label, remote=remote
                )
                mark_spaces_dirty()
                await ws.send(json.dumps({"type": "command_result", "command": "rename_tab", "ok": renamed}))
            elif msg_type == "close_tab":
                # Destructive, and the relay is the wrong place to second-guess it: closing a tab
                # takes its panes with it. Clients confirm; this logs who asked.
                tab_id = msg.get("tab_id", "")
                ok, remote, error = resolve_space("tab", tab_id, msg.get("host", ""))
                if not ok:
                    await ws.send(json.dumps({"type": "error", "message": error}))
                    continue
                log.info("Close tab from %s (%s): tab=%s", ip, device, tab_id)
                audit("close_tab", ip, device, "", f"tab={tab_id}")
                closed = await asyncio.to_thread(
                    _mutate_herdr, "tab", "close", tab_id, remote=remote
                )
                mark_spaces_dirty()
                await ws.send(json.dumps({"type": "command_result", "command": "close_tab", "ok": closed}))
            elif msg_type == "rename_agent":
                # herdr's own label for the pane, which is what `agents` reports as `label` and
                # what every client shows as the card title. Nothing is typed into the agent.
                pane_id = msg.get("pane_id", "")
                if pane_id not in known_panes:
                    await ws.send(json.dumps({"type": "error", "message": "unknown pane_id"}))
                    continue
                label = clean_label(msg.get("label", ""))
                clear = bool(msg.get("clear"))
                if not label and not clear:
                    await ws.send(json.dumps({"type": "error", "message": f"label empty, leading dash, or over {MAX_LABEL_LEN} chars"}))
                    continue
                remote = pane_remote_map.get(pane_id)
                log.info("Rename agent from %s (%s): pane=%s label=%r", ip, device, pane_id, label)
                audit("rename_agent", ip, device, pane_id, f"label={label!r}" if label else "clear")
                args = ("agent", "rename", pane_id, "--clear") if clear else ("agent", "rename", pane_id, label)
                renamed = await asyncio.to_thread(
                    _mutate_herdr, *args, remote=remote
                )
                await ws.send(json.dumps({"type": "command_result", "command": "rename_agent", "ok": renamed}))
            elif msg_type == "upload_start":
                await start_upload(ws, upload_slot, msg)
            elif msg_type == "upload_chunk":
                await append_upload_chunk(ws, upload_slot, msg)
            elif msg_type == "upload_end":
                await finish_upload(ws, upload_slot, msg, ip, device)
            elif msg_type == "upload_cancel":
                await cancel_upload(upload_slot, msg)
            elif msg_type == "push_subscribe":
                sub = msg.get("subscription")
                if sub and sub not in push_subscriptions:
                    push_subscriptions.append(sub)
                    _save_push_subs()
                    log.info("Push subscription added from %s (%s)", ip, device)
                await ws.send(json.dumps({"type": "push_subscribed", "ok": True}))
            elif msg_type == "push_unsubscribe":
                sub = msg.get("subscription")
                if sub and sub in push_subscriptions:
                    push_subscriptions.remove(sub)
                    _save_push_subs()
                await ws.send(json.dumps({"type": "push_unsubscribed", "ok": True}))
    except (ConnectionClosedError, ConnectionClosedOK):
        pass
    finally:
        duration = int(time.monotonic() - connected_at)
        log.info("Client disconnected: ip=%s device=%s duration=%ds", ip, device, duration)
        clients.discard(ws)
        # A closed connection can never finish its upload, so the partial file goes with it.
        await drop_upload(upload_slot)


class UDPPlugin(asyncio.DatagramProtocol):
    def datagram_received(self, data, addr):
        # Bound to 127.0.0.1:8376 with no token, so anything running on this host can queue an
        # event. An id off this socket is dropped rather than cleaned: the datagram is a whole
        # agent_event, and one with a forged id has nothing left worth processing.
        try:
            event = json.loads(data.decode())
        except Exception:
            return
        if not event_ids_are_safe(event):
            return
        event_queue.put_nowait(event)


def start_mdns():
    try:
        from zeroconf import Zeroconf, ServiceInfo
        import socket as sock_mod
        ip = sock_mod.gethostbyname(sock_mod.gethostname())
        info = ServiceInfo(
            "_herdr-remote._tcp.local.", "herdr-remote._herdr-remote._tcp.local.",
            addresses=[sock_mod.inet_aton(ip)], port=WS_PORT,
        )
        zc = Zeroconf()
        threading.Thread(target=zc.register_service, args=(info,), daemon=True).start()
        log.info("mDNS registering at %s", ip)
        return zc, info
    except Exception as e:
        log.warning("mDNS skipped: %s", e)
        return None, None


async def main():
    loop = asyncio.get_running_loop()
    zc = info = udp_transport = server = None
    tasks = []
    loop_signal_handlers = []
    fallback_signal_handlers = {}
    stop = loop.create_future()

    def resolve_stop():
        if not stop.done():
            stop.set_result(None)

    def request_stop(*_):
        loop.call_soon_threadsafe(resolve_stop)

    try:
        zc, info = start_mdns()
        try:
            udp_transport, _ = await loop.create_datagram_endpoint(
                UDPPlugin, local_addr=("127.0.0.1", 8376)
            )
        except OSError:
            log.warning("UDP 8376 in use, plugin push disabled")
        tasks = [
            asyncio.create_task(poll_loop()),
            asyncio.create_task(event_push()),
            asyncio.create_task(hc_event_loop()),
        ]
        # ping_timeout defaults to 20s, which a phone cannot meet: Android dozes the radio in a
        # backgrounded tab and the pong lands late, so the server hangs up on a client that is
        # fine. Keep pinging (it holds the proxy path open) but give the pong room.
        server = await serve(handle_client, RELAY_HOST, WS_PORT, process_request=process_request,
                             ping_interval=20, ping_timeout=90)
        hosts = ["local"] + REMOTES
        log.info("herdr-remote relay on %s:%d (WebSocket + HTTP POST)", RELAY_HOST, WS_PORT)
        if VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY and VAPID_SUBJECT_IS_DEFAULT:
            log.warning(
                "HERDR_VAPID_SUBJECT is unset. Apple Web Push rejects the default %r with "
                "403 BadJwtToken, so iOS devices will subscribe successfully and then never "
                "receive a notification. Set it to a real mailto: address or https: URL.",
                VAPID_SUBJECT,
            )
        log.info("Polling: %s", ", ".join(hosts))
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, request_stop)
                loop_signal_handlers.append(sig)
            except NotImplementedError:
                fallback_signal_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, request_stop)
        await stop
    finally:
        for sig in loop_signal_handlers:
            loop.remove_signal_handler(sig)
        for sig, handler in fallback_signal_handlers.items():
            signal.signal(sig, handler)
        if server is not None:
            server.close()
            await server.wait_closed()
        if udp_transport is not None:
            udp_transport.close()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await flush_activity()
        if zc is not None:
            try:
                if info is not None:
                    # unregister_service submits a coroutine to zeroconf's own loop and waits on
                    # .result(). Called from this loop it deadlocks against itself until zeroconf
                    # gives up at _LOADED_SYSTEM_TIMEOUT -- measured 10.4s of a shutdown that
                    # should be instant, on every restart. register_service was already on its own
                    # thread; the teardown beside it never was.
                    await asyncio.to_thread(zc.unregister_service, info)
            finally:
                zc.close()


if __name__ == "__main__":
    asyncio.run(main())
