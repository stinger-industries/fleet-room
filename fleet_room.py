#!/usr/bin/env python3
"""fleet room: one command that lets any session hand a brief to Claude, Codex,
Grok, Antigravity or Gemini in the background, enforce a stop time, and get the
answer back. Many sessions can open many rooms at once.

Standard library only. Windows and Linux.

Layout under FLEET_ROOM_HOME (default ~/fleet-rooms):
  rooms/<room>/room.json                who opened it, when, default cwd
  rooms/<room>/jobs/<job>/brief.md      the brief as handed to the partner
  rooms/<room>/jobs/<job>/meta.json     partner, pid, state, times, exit code
  rooms/<room>/jobs/<job>/run.log       START / PID / DONE lines
  rooms/<room>/jobs/<job>/stdout.txt    the partner's answer
  rooms/<room>/jobs/<job>/stderr.txt
  inbox/<room>.jsonl                    messages scoped to that room
  inbox/all.jsonl                       explicit broadcast messages only
  cursors/<reader>.json                 how far each reader has read each inbox
  tools.md                              the tools block prepended to every brief
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

IS_WINDOWS = os.name == "nt"
IS_DARWIN = sys.platform == "darwin"
_DEFAULT_HOME = str(Path.home() / "fleet-rooms")
HOME = Path(os.environ.get("FLEET_ROOM_HOME") or _DEFAULT_HOME)
MIN_FREE_GB = float(os.environ.get("FLEET_ROOM_MIN_FREE_GB", "2"))
MAX_CODEX_RUNNING = int(os.environ.get("FLEET_ROOM_MAX_CODEX", "3"))
DEFAULT_STOP_MINUTES = 25
PING_TIMEOUT_SEC = 180
GROK_CLOSING_LINE = "write your full answer as your final message"
# Default models passed to Codex and Antigravity (override via env vars).
CODEX_MODEL = os.environ.get("FLEET_ROOM_CODEX_MODEL", "gpt-5")
ANTIGRAVITY_MODEL = os.environ.get("FLEET_ROOM_ANTIGRAVITY_MODEL", "gemini-2.5-pro")
# The Gemini CLI counts as a paid partner only on Google account sign-in ("oauth-personal").
# FLEET_ROOM_GEMINI_DIR exists for tests; default is ~/.gemini.
GEMINI_DIR = Path(os.environ.get("FLEET_ROOM_GEMINI_DIR") or (Path.home() / ".gemini"))
BRIEF_FIELDS = ("Order", "Owner quote", "Stop time", "Result file")
PARTNERS = ("claude", "codex", "grok", "antigravity", "gemini")
SANDBOX_CHOICES = ("read-only", "workspace-write", "danger-full-access")
DEFAULT_SANDBOX = "read-only"

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$")
SAFE_ARG_RE = re.compile(r"^[A-Za-z0-9._:@/+=,-]{1,128}$")
WIN_BATCH_UNSAFE_RE = re.compile(r'[\r\n\x00&|<>^%!]')

# ANSI / VT100 escape sequences and non-printable control characters.
ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-?]*[ -/]*[@-~]"            # CSI
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC
    r"|[PX^_][^\x1b]*\x1b\\"           # DCS / SOS / PM / APC
    r"|[@-Z\\-_]"                      # 2-byte Fe
    r")"
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")

# Minimal environment allowlist for child partner processes and detached runners.
ALLOWED_ENV_KEYS = frozenset({
    "PATH", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
    "TEMP", "TMP", "TMPDIR", "SYSTEMROOT", "COMSPEC", "PATHEXT",
    "WINDIR", "PROGRAMDATA", "HOMEDRIVE", "HOMEPATH",
    "LANG", "LC_ALL", "LC_CTYPE", "TERM", "COLORTERM", "NO_COLOR",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
})
ALLOWED_FLEET_ENV_KEYS = frozenset({
    "FLEET_ROOM_HOME", "FLEET_ROOM_SESSION", "FLEET_ROOM_READER",
    "FLEET_ROOM_MIN_FREE_GB", "FLEET_ROOM_MAX_CODEX",
    "FLEET_ROOM_CODEX_MODEL", "FLEET_ROOM_ANTIGRAVITY_MODEL",
    "FLEET_ROOM_GEMINI_DIR", "FLEET_ROOM_PARTNERS",
})

# How each partner is launched by default (approval-gated / read-only).
# "stdin" partners read the brief on standard input; "file" partners receive a pointer
# to brief.md so brief contents never appear in process arguments.
# Opt-in unsafe_flags are only added when --unsafe-auto-approve or FLEET_ROOM_ALLOW_UNSAFE=1 is set.
DEFAULT_PARTNERS = {
    "claude": {
        "argv": ["claude", "-p", "--output-format", "text"],
        "brief": "stdin",
        "model_flag": ["--model"],
        "model_after": 0,
        "unsafe_flags": ["--dangerously-skip-permissions"],
        "unsafe_after": 0,
    },
    "codex": {
        "argv": ["codex", "exec", "--model", CODEX_MODEL, "--sandbox", "{sandbox}",
                 "--skip-git-repo-check", "-C", "{cwd}", "-"],
        "brief": "stdin",
        "model_flag": ["--model"],
        "model_after": 1,
        "unsafe_flags": ["-c", "approval_policy=never"],
        "unsafe_after": 1,
    },
    "grok": {
        "argv": ["grok", "-p", "{brief}"],
        "brief": "file",
        "model_flag": [],
        "unsafe_flags": ["--always-approve"],
        "unsafe_after": 0,
    },
    "antigravity": {
        "argv": ["agy", "--print", "{brief}", "--model", ANTIGRAVITY_MODEL,
                 "--output-format", "text", "--print-timeout", "0"],
        "brief": "file",
        "model_flag": [],
        "model_replace": ANTIGRAVITY_MODEL,
        "unsafe_flags": ["--mode", "auto", "--dangerously-skip-permissions"],
        "unsafe_after": 0,
    },
    "gemini": {
        "argv": ["gemini", "-o", "text", "-p", "Do what the brief above says."],
        "brief": "stdin",
        "model_flag": ["-m"],
        "model_after": 0,
        "ready": "gemini_oauth",
        "unsafe_flags": ["--approval-mode", "yolo"],
        "unsafe_after": 0,
    },
}

def default_tools_md() -> str:
    py = sys.executable or "python"
    script = str(Path(__file__).resolve())
    cmd = f'"{py}" "{script}"' if IS_WINDOWS else f"{shlex.quote(py)} {shlex.quote(script)}"
    return (
        "## Tools you have\n"
        "You are a partner in a fleet room.\n\n"
        "- Fleet room (coordinate with the session and other partners):\n"
        f'    {cmd} say <room|all> "<text>" --from <you>\n'
        f"    {cmd} inbox --room <room> --as <you>\n"
        f"    {cmd} status <room>\n\n"
        "Write your final answer to the Result file named in the brief.\n"
    )


TOOLS_MD = default_tools_md()

BRIEF_TEMPLATE = """# Brief
Order: <what to do, in full>
Owner quote: "<owner's words, verbatim>"
Stop time: <clock time or minutes; the room kills the run after --stop-minutes>
Result file: <absolute path the partner writes its answer to>
Row: <package> <row id>

## Files
<repo and files to touch; what not to touch>

## DONE means
<the check that proves it: a test, a walk step, a value read>
"""


# ----------------------------------------------------------------------------- security & helpers

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def sanitize_terminal(text: str) -> str:
    """Strip ANSI/OSC escape sequences and unsafe control chars while preserving newlines and tabs."""
    if not text:
        return ""
    cleaned = text.replace("\r\n", "\n").replace("\r", "")
    cleaned = ANSI_ESCAPE_RE.sub("", cleaned)
    cleaned = CONTROL_CHAR_RE.sub("", cleaned)
    return cleaned


def validate_id(value: str, label: str = "identifier") -> str:
    if not isinstance(value, str) or not ID_RE.fullmatch(value) or ".." in value:
        raise SystemExit(f"fleet-room: invalid {label}: {value!r}")
    return value


def validate_safe_arg(value: str, label: str) -> str:
    if not isinstance(value, str) or not SAFE_ARG_RE.fullmatch(value):
        raise SystemExit(f"fleet-room: invalid {label}: {value!r}")
    return value


def _is_link_or_reparse(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if stat.S_ISLNK(st.st_mode):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & 0x0400:  # FILE_ATTRIBUTE_REPARSE_POINT on Windows
        return True
    return False


def _chmod_owner(path: Path, *, is_dir: bool) -> None:
    if IS_WINDOWS:
        return
    try:
        os.chmod(path, 0o700 if is_dir else 0o600)
    except OSError:
        pass


def ensure_dir(path: Path) -> Path:
    if path.exists() and _is_link_or_reparse(path):
        raise SystemExit(f"fleet-room: refusing symlink/reparse directory: {path}")
    path.mkdir(parents=True, exist_ok=True)
    _chmod_owner(path, is_dir=True)
    return path


def ensure_home() -> Path:
    if HOME.exists():
        if _is_link_or_reparse(HOME):
            raise SystemExit(f"fleet-room: FLEET_ROOM_HOME must not be a symlink or reparse point: {HOME}")
        if not IS_WINDOWS:
            st = os.lstat(HOME)
            if st.st_uid != os.getuid():
                raise SystemExit(f"fleet-room: FLEET_ROOM_HOME is not owned by the current user: {HOME}")
    ensure_dir(HOME)
    return HOME


def assert_contained(root: Path, target: Path) -> Path:
    """Verify target stays strictly inside root and no existing component is a symlink/reparse point."""
    if root.exists() and _is_link_or_reparse(root):
        raise SystemExit(f"fleet-room: trusted root is a symlink/reparse point: {root}")
    root_res = root.resolve()
    # Walk from target up toward root checking existing components for links/reparse points.
    cur = target
    checked = 0
    while checked < 32:
        if cur.exists() and _is_link_or_reparse(cur):
            raise SystemExit(f"fleet-room: refusing symlink/reparse point in path: {cur}")
        if cur == root or cur == cur.parent:
            break
        cur = cur.parent
        checked += 1
    target_res = target.resolve()
    if target_res != root_res and not target_res.is_relative_to(root_res):
        raise SystemExit(f"fleet-room: path escapes trusted root: {target}")
    return target_res


def read_json(path: Path, default=None):
    if path.exists() and _is_link_or_reparse(path):
        raise SystemExit(f"fleet-room: refusing symlink/reparse file: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as e:
        raise SystemExit(f"fleet-room: {path} is not valid JSON: {e}")


def write_text_private(path: Path, text: str) -> None:
    ensure_dir(path.parent)
    if path.exists() and _is_link_or_reparse(path):
        raise SystemExit(f"fleet-room: refusing symlink/reparse file: {path}")
    tmp = path.parent / f".{path.name}.{secrets.token_hex(6)}.tmp"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        _chmod_owner(tmp, is_dir=False)
        os.replace(tmp, path)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_json(path: Path, data) -> None:
    write_text_private(path, json.dumps(data, indent=2, ensure_ascii=False))


def append_line(path: Path, line: str) -> None:
    ensure_dir(path.parent)
    if path.exists() and _is_link_or_reparse(path):
        raise SystemExit(f"fleet-room: refusing symlink/reparse file: {path}")
    flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(line.rstrip("\n") + "\n")
    _chmod_owner(path, is_dir=False)


def resolve_executable(exe: str) -> str:
    """Resolve an executable safely without allowing CWD or relative-path hijacks."""
    if not exe:
        raise OSError("empty executable name")
    if os.path.isabs(exe):
        p = Path(exe)
        if not p.is_file():
            raise OSError(f"executable does not exist: {exe}")
        return str(p)
    if "/" in exe or "\\" in exe:
        raise OSError(f"refusing relative executable path: {exe}")
    raw_path = os.environ.get("PATH", "")
    safe_dirs = [
        d for d in raw_path.split(os.pathsep)
        if d and d not in (".", "..") and os.path.isabs(d)
    ]
    if IS_WINDOWS:
        # Walk trusted absolute PATH directories explicitly because shutil.which on Windows
        # implicitly prepends os.curdir (CWD) even when "." is omitted from PATH.
        exts = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if e]
        lower_exe = exe.lower()
        candidates = [exe] if any(lower_exe.endswith(e.lower()) for e in exts) else [exe + e for e in exts]
        for d in safe_dirs:
            base = Path(d)
            for name in candidates:
                cand = base / name
                if cand.is_file():
                    return str(cand.resolve())
        raise OSError(f"executable not found on trusted PATH: {exe}")
    found = shutil.which(exe, path=os.pathsep.join(safe_dirs))
    if not found:
        raise OSError(f"executable not found on trusted PATH: {exe}")
    return str(Path(found).resolve())


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if IS_WINDOWS:
        STILL_ACTIVE = 259
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def process_start_time(pid: int) -> int | None:
    """Return an OS-specific process creation timestamp token for PID reuse verification."""
    if pid <= 0:
        return None
    if IS_WINDOWS:
        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            ct, et, kt, ut = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            if not k32.GetProcessTimes(h, ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            return (ct.dwHighDateTime << 32) | ct.dwLowDateTime
        finally:
            k32.CloseHandle(h)
    if sys.platform == "darwin":
        try:
            res = subprocess.run(["/bin/ps", "-o", "lstart=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
            txt = (res.stdout or "").strip()
            if res.returncode != 0 or not txt:
                return None
            return int(hashlib.sha256(txt.encode("utf-8")).hexdigest()[:15], 16)
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
    try:
        stat_txt = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        rparen = stat_txt.rfind(")")
        if rparen == -1:
            return None
        fields = stat_txt[rparen + 2:].split()
        # Field 22 in /proc/pid/stat is starttime (index 19 after comm).
        return int(fields[19])
    except (OSError, ValueError, IndexError):
        return None


def pid_matches(pid: int, expected_start_time: int | None = None) -> bool:
    if not pid_alive(pid):
        return False
    if expected_start_time is not None:
        actual = process_start_time(pid)
        if actual is None or actual != expected_start_time:
            return False
    return True


def kill_process(pid: int, expected_start_time: int | None = None) -> None:
    """Stop a verified process tree started by this room. Never by name."""
    if not pid_matches(pid, expected_start_time):
        return
    if IS_WINDOWS:
        taskkill = resolve_executable("taskkill")
        subprocess.run([taskkill, "/T", "/F", "/PID", str(pid)], capture_output=True, timeout=30)
    else:
        import signal
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


def _free_memory_gb_darwin() -> float | None:
    """Free physical memory on macOS from vm_stat: free + inactive + speculative pages."""
    try:
        res = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    text = res.stdout
    m = re.search(r"page size of (\d+) bytes", text)
    page = int(m.group(1)) if m else 4096
    counts = {}
    for line in text.splitlines():
        lm = re.match(r"^(Pages [^:]+):\s+(\d+)\.?\s*$", line)
        if lm:
            counts[lm.group(1)] = int(lm.group(2))
    free_pages = (counts.get("Pages free", 0)
                  + counts.get("Pages inactive", 0)
                  + counts.get("Pages speculative", 0))
    if free_pages <= 0:
        return None
    return free_pages * page / 1024 ** 3


def free_memory_gb() -> float | None:
    """Read free physical memory. None means it could not be read."""
    if IS_WINDOWS:
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return None
        return st.ullAvailPhys / 1024 ** 3
    if IS_DARWIN:
        return _free_memory_gb_darwin()
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / 1024 ** 2
    except OSError:
        return None
    return None


def partners_table() -> dict:
    override = os.environ.get("FLEET_ROOM_PARTNERS")
    if override:
        table = read_json(Path(override))
        if not isinstance(table, dict):
            raise SystemExit(f"fleet-room: FLEET_ROOM_PARTNERS must be a JSON object, got {override}")
        return table
    return DEFAULT_PARTNERS


def child_env(*, include_fleet_vars: bool = True) -> dict:
    """Minimal allowlisted environment for child processes.
    Prevents leaking arbitrary API keys, cloud credentials, or session overrides."""
    allowed = ALLOWED_ENV_KEYS | (ALLOWED_FLEET_ENV_KEYS if include_fleet_vars else frozenset())
    out = {}
    for k, v in os.environ.items():
        key_norm = k.upper() if IS_WINDOWS else k
        if key_norm in allowed:
            out[k] = v
    return out


class Lock:
    """One dispatcher at a time reads the counts and starts a job. O_EXCL file; stale after 60 s."""

    def __init__(self, path: Path):
        self.path = path
        self.fd = None

    def __enter__(self):
        ensure_dir(self.path.parent)
        deadline = time.monotonic() + 15
        while True:
            try:
                self.fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.write(self.fd, str(os.getpid()).encode())
                _chmod_owner(self.path, is_dir=False)
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 60:
                        self.path.unlink()
                        continue
                except FileNotFoundError:
                    continue
                if time.monotonic() > deadline:
                    raise SystemExit(f"fleet-room: dispatch lock held too long: {self.path}")
                time.sleep(0.1)

    def __exit__(self, *exc):
        if self.fd is not None:
            os.close(self.fd)
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


# ----------------------------------------------------------------------------- paths

def rooms_dir() -> Path:
    return ensure_home() / "rooms"


def room_dir(room: str) -> Path:
    validate_id(room, "room id")
    d = assert_contained(rooms_dir(), rooms_dir() / room)
    rj = d / "room.json"
    if not rj.exists() or _is_link_or_reparse(rj):
        raise SystemExit(f"fleet-room: no such room: {room}  (python fleet_room.py rooms)")
    return d


def job_dir(room: str, job: str) -> Path:
    validate_id(job, "job id")
    rd = room_dir(room)
    d = assert_contained(rd / "jobs", rd / "jobs" / job)
    mj = d / "meta.json"
    if not mj.exists() or _is_link_or_reparse(mj):
        raise SystemExit(f"fleet-room: no such job {job} in room {room}  (python fleet_room.py status {room})")
    return d


def inbox_path(to: str) -> Path:
    validate_id(to, "inbox name")
    inbox_root = ensure_home() / "inbox"
    return assert_contained(inbox_root, inbox_root / f"{to}.jsonl")


def tools_text() -> str:
    home = ensure_home()
    p = assert_contained(home, home / "tools.md")
    if not p.exists():
        write_text_private(p, default_tools_md())
    else:
        if _is_link_or_reparse(p):
            raise SystemExit(f"fleet-room: refusing symlink/reparse tools.md: {p}")
        if not IS_WINDOWS:
            st = os.lstat(p)
            if st.st_uid != os.getuid() or (st.st_mode & 0o022):
                raise SystemExit(f"fleet-room: tools.md must be owner-only and not group/world writable: {p}")
    return p.read_text(encoding="utf-8")


def update_meta(jdir: Path, *, preserve_stopped: bool = True, **updates) -> dict:
    """Locked field-level merge into meta.json so parent/runner/stop never clobber each other."""
    with Lock(jdir / ".meta.lock"):
        current = read_json(jdir / "meta.json")
        if preserve_stopped and current.get("state") == "stopped":
            updates.pop("state", None)
            updates.pop("ended", None)
            updates.pop("exit_code", None)
        current.update(updates)
        write_json(jdir / "meta.json", current)
        return current


# ----------------------------------------------------------------------------- inbox

def post(kind: str, to: str, text: str, *, sender: str, room: str | None = None,
         job: str | None = None, partner: str | None = None) -> dict:
    validate_id(to, "inbox target")
    msg = {"id": new_id("m"), "ts": now_iso(), "kind": kind, "from": sender, "to": to,
           "room": room, "job": job, "partner": partner, "text": text}
    line = json.dumps(msg, ensure_ascii=False)
    append_line(inbox_path(to), line)
    return msg


def cursor_path(reader: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", reader).lstrip(".") or "anon"
    safe = safe[:80]
    cursors_root = ensure_home() / "cursors"
    return assert_contained(cursors_root, cursors_root / f"{safe}.json")


def read_inbox(reader: str, to: str, *, mark: bool) -> list[dict]:
    path = inbox_path(to)
    if not path.exists():
        return []
    if _is_link_or_reparse(path):
        raise SystemExit(f"fleet-room: refusing symlink/reparse inbox: {path}")
    cursors = read_json(cursor_path(reader), {}) or {}
    start = int(cursors.get(to, 0))
    data = path.read_bytes()
    if start > len(data):          # inbox was truncated or replaced; start over
        start = 0
    chunk = data[start:]
    msgs = []
    for raw in chunk.decode("utf-8", errors="replace").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            msgs.append(json.loads(raw))
        except json.JSONDecodeError:
            msgs.append({"kind": "unreadable", "text": raw, "ts": "", "from": "?", "to": to})
    if mark:
        cursors[to] = len(data)
        write_json(cursor_path(reader), cursors)
    return msgs


def format_msg(m: dict) -> str:
    where = sanitize_terminal(str(m.get("room") or m.get("to") or ""))
    who = sanitize_terminal(str(m.get("partner") or m.get("from") or ""))
    to = sanitize_terminal(str(m.get("to") or ""))
    kind = sanitize_terminal(str(m.get("kind") or "?"))
    ts = sanitize_terminal(str(m.get("ts") or ""))
    job = sanitize_terminal(str(m.get("job") or ""))
    tail = f" job={job}" if job else ""
    text = sanitize_terminal(str(m.get("text") or ""))
    return f"{ts}  [{kind}]  {who} -> {to}  room={where}{tail}\n    {text}"


# ----------------------------------------------------------------------------- brief

def check_brief(text: str, *, loose: bool) -> list[str]:
    """Check the four required fields and exactly one Row line. Returns the problems."""
    if loose:
        return []
    problems = []
    for field in BRIEF_FIELDS:
        pattern = rf"^\s*(?:#+\s*)?(?:\*\*)?{re.escape(field)}(?:\*\*)?\s*:"
        if not re.search(pattern, text, re.I | re.M):
            problems.append(f"missing field '{field}:'")
    rows = re.findall(r"^\s*Row:\s*\S+\s+\S+", text, re.M)
    if len(rows) != 1:
        problems.append(f"need exactly one 'Row: <package> <row id>' line, found {len(rows)}")
    return problems


def build_argv(partner: str, spec: dict, *, brief_text: str, cwd: Path, sandbox: str,
               model: str | None, unsafe_auto_approve: bool = False,
               resolve_bin: bool = False) -> list[str]:
    validate_safe_arg(sandbox, "sandbox")
    if model is not None:
        validate_safe_arg(model, "model")
    argv = [a.format(brief=brief_text, cwd=str(cwd), sandbox=sandbox) if "{" in a else a for a in spec["argv"]]
    if unsafe_auto_approve and spec.get("unsafe_flags"):
        uat = int(spec.get("unsafe_after", 0)) + 1
        argv = argv[:uat] + list(spec["unsafe_flags"]) + argv[uat:]
    if model:
        if spec.get("model_replace"):
            argv = [model if a == spec["model_replace"] else a for a in argv]
        else:
            flag = spec.get("model_flag") or []
            if not flag:
                raise SystemExit(f"fleet-room: {partner} does not take a model flag here")
            at = int(spec.get("model_after", 0)) + 1
            argv = argv[:at] + list(flag) + [model] + argv[at:]
    if resolve_bin and argv:
        resolved = resolve_executable(argv[0])
        if IS_WINDOWS and resolved.lower().endswith((".cmd", ".bat")):
            for arg in argv[1:]:
                if WIN_BATCH_UNSAFE_RE.search(arg):
                    raise OSError(f"refusing unsafe argument for Windows batch wrapper {resolved}")
        argv[0] = resolved
    return argv


def brief_pointer(brief_file: Path, length: int) -> str:
    """Pointer handed to file-mode partners so brief contents never appear in process arguments."""
    return (f"Your brief ({length} characters) is in the file:\n"
            f"{brief_file}\n"
            f"Read that file first, in full. Then do exactly what it says, and write your answer to the "
            f"Result file it names. If you cannot read the file, say so and stop.")


def gemini_auth() -> tuple[str, bool]:
    """(selected auth type, whether a Google sign-in credential file exists)."""
    settings = read_json(GEMINI_DIR / "settings.json", {}) or {}
    selected = ((settings.get("security") or {}).get("auth") or {}).get("selectedType") or settings.get("selectedAuthType") or "none"
    return selected, (GEMINI_DIR / "oauth_creds.json").exists()


def not_ready_reason(partner: str, spec: dict) -> str | None:
    """Why a partner must not be started now, or None."""
    if spec.get("ready") == "gemini_oauth":
        selected, has_creds = gemini_auth()
        if selected != "oauth-personal":
            return (f"the Gemini CLI is on '{selected}' auth, not the Google account sign-in; that is not the "
                    f"subscription. Set security.auth.selectedType to oauth-personal in your Gemini settings "
                    f"and sign in once with: gemini")
        if not has_creds:
            return "the Gemini CLI is set to the Google sign-in but has not signed in yet; run: gemini (once, pick Login with Google)"
    return None


# ----------------------------------------------------------------------------- jobs

def running_jobs(partner: str | None = None) -> list[tuple[Path, dict]]:
    out = []
    if not rooms_dir().exists():
        return out
    for meta_path in rooms_dir().glob("*/jobs/*/meta.json"):
        if _is_link_or_reparse(meta_path):
            continue
        meta = read_json(meta_path, {})
        if meta.get("state") != "running":
            continue
        if partner and meta.get("partner") != partner:
            continue
        out.append((meta_path.parent, meta))
    return out


def refresh_state(jdir: Path, meta: dict) -> dict:
    """A running job whose runner died without writing is 'lost'. Everything else is as written."""
    if meta.get("state") == "running":
        runner_ok = pid_matches(int(meta.get("runner_pid") or 0), meta.get("runner_start_time"))
        partner_ok = pid_matches(int(meta.get("pid") or 0), meta.get("pid_start_time"))
        if not runner_ok and not partner_ok:
            return update_meta(jdir, state="lost", ended=now_iso())
    return meta


def start_job(room: str, partner: str, brief_file: Path, *, cwd: Path | None, stop_minutes: int,
              sandbox: str, model: str | None, loose: bool, no_tools: bool, sender: str,
              allow_writes: bool = False, unsafe_auto_approve: bool = False) -> str:
    unsafe = bool(unsafe_auto_approve or os.environ.get("FLEET_ROOM_ALLOW_UNSAFE") == "1")
    if sandbox not in SANDBOX_CHOICES:
        raise SystemExit(f"fleet-room: invalid sandbox '{sandbox}'; choose from {', '.join(SANDBOX_CHOICES)}")
    if sandbox != "read-only" and not (allow_writes or unsafe):
        raise SystemExit(
            f"fleet-room: sandbox '{sandbox}' requires explicit --allow-writes or --unsafe-auto-approve "
            f"(default is read-only)"
        )
    if sandbox == "danger-full-access" and not unsafe:
        raise SystemExit(
            "fleet-room: sandbox 'danger-full-access' requires explicit --unsafe-auto-approve "
            "(or FLEET_ROOM_ALLOW_UNSAFE=1)"
        )
    table = partners_table()
    if partner not in table:
        raise SystemExit(f"fleet-room: unknown partner '{partner}'; have {', '.join(table)}")
    rd = room_dir(room)
    rj = read_json(rd / "room.json")
    if rj.get("closed"):
        raise SystemExit(f"fleet-room: room {room} is closed")
    work_cwd = Path(cwd or rj.get("cwd") or os.getcwd()).resolve()
    if not work_cwd.is_dir():
        raise SystemExit(f"fleet-room: cwd does not exist: {work_cwd}")
    try:
        brief_text = Path(brief_file).read_text(encoding="utf-8-sig")
    except OSError as e:
        raise SystemExit(f"fleet-room: cannot read brief: {e}")
    problems = check_brief(brief_text, loose=loose)
    if problems:
        raise SystemExit("fleet-room: brief refused:\n  " + "\n  ".join(problems)
                         + "\n  (python fleet_room.py brief-template shows the shape; --loose skips this check)")
    if not no_tools:
        brief_text = tools_text().rstrip() + "\n\n" + brief_text
    if partner == "grok" and GROK_CLOSING_LINE not in brief_text.lower():
        brief_text = brief_text.rstrip() + "\n\n" + GROK_CLOSING_LINE + "\n"
    spec = table[partner]
    reason = not_ready_reason(partner, spec)
    if reason:
        raise SystemExit(f"fleet-room: {partner} not started: {reason}")

    with Lock(ensure_home() / "locks" / "dispatch.lock"):
        free = free_memory_gb()
        if free is None:
            print("fleet-room: warning: could not read free memory on this platform; proceeding", file=sys.stderr)
        elif free < MIN_FREE_GB:
            raise SystemExit(f"fleet-room: {free:.1f} GB free, need {MIN_FREE_GB:g} GB to start a partner (set FLEET_ROOM_MIN_FREE_GB to adjust)")
        if partner == "codex":
            live = [m for d, m in running_jobs("codex") if refresh_state(d, m).get("state") == "running"]
            if len(live) >= MAX_CODEX_RUNNING:
                raise SystemExit(f"fleet-room: {len(live)} Codex runs already going; the cap is {MAX_CODEX_RUNNING}")
        job = new_id("j")
        jdir = assert_contained(rd / "jobs", rd / "jobs" / job)
        ensure_dir(jdir)
        write_text_private(jdir / "brief.md", brief_text)
        preview_argv = build_argv(
            partner, spec, brief_text="<brief-file>", cwd=work_cwd, sandbox=sandbox,
            model=model, unsafe_auto_approve=unsafe, resolve_bin=False,
        )
        meta = {
            "job": job, "room": room, "partner": partner, "state": "queued",
            "pid": None, "pid_start_time": None,
            "runner_pid": None, "runner_start_time": None,
            "cwd": str(work_cwd), "sandbox": sandbox, "model": model,
            "unsafe_auto_approve": unsafe, "stop_minutes": stop_minutes,
            "sent_by": sender, "created": now_iso(), "started": None, "ended": None,
            "exit_code": None, "argv": preview_argv,
        }
        write_json(jdir / "meta.json", meta)
        runner = [sys.executable, str(Path(__file__).resolve()), "_run", str(jdir)]
        kwargs = {
            "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
            "cwd": str(work_cwd), "env": child_env(include_fleet_vars=True),
        }
        if IS_WINDOWS:
            base = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                proc = subprocess.Popen(runner, creationflags=base | subprocess.CREATE_BREAKAWAY_FROM_JOB, **kwargs)
            except OSError:
                proc = subprocess.Popen(runner, creationflags=base, **kwargs)
        else:
            proc = subprocess.Popen(runner, start_new_session=True, **kwargs)
        runner_start = process_start_time(proc.pid)
        meta = update_meta(
            jdir,
            runner_pid=proc.pid,
            runner_start_time=runner_start,
            **({"state": "running"} if read_json(jdir / "meta.json").get("state") == "queued" else {}),
        )
    post("job.started", room, f"{partner} started on {Path(brief_file).name} (stop in {stop_minutes} min)",
         sender=sender, room=room, job=job, partner=partner)
    return job


def validate_runner_jobdir(raw_jobdir: Path) -> Path:
    """Ensure _run only executes a real room/job directory strictly inside FLEET_ROOM_HOME/rooms."""
    rroot = rooms_dir()
    jdir = assert_contained(rroot, raw_jobdir)
    try:
        rel = jdir.relative_to(rroot.resolve())
    except ValueError:
        raise SystemExit(f"fleet-room: invalid job directory outside rooms root: {raw_jobdir}")
    if len(rel.parts) != 3 or rel.parts[1] != "jobs":
        raise SystemExit(f"fleet-room: invalid job directory layout: {raw_jobdir}")
    validate_id(rel.parts[0], "room id")
    validate_id(rel.parts[2], "job id")
    mj = jdir / "meta.json"
    if not mj.is_file() or _is_link_or_reparse(mj):
        raise SystemExit(f"fleet-room: missing or invalid meta.json in {jdir}")
    return jdir


def run_job(raw_jdir: Path) -> int:
    """The detached runner. Launches the partner, enforces the stop time, records the end, posts the alert."""
    jdir = validate_runner_jobdir(raw_jdir)
    meta = read_json(jdir / "meta.json")
    table = partners_table()
    spec = table[meta["partner"]]
    brief_path = assert_contained(jdir, jdir / "brief.md")
    brief_text = brief_path.read_text(encoding="utf-8")
    brief_mode = spec.get("brief", "stdin")
    if brief_mode == "stdin":
        handed = "stdin"
        arg_brief = ""
    else:
        # Never pass raw brief contents on the command line; always hand a pointer to brief.md.
        handed = "file"
        arg_brief = brief_pointer(brief_path, len(brief_text))
    meta["brief_handed"] = handed
    log = jdir / "run.log"
    append_line(log, f"START {now_iso()} partner={meta['partner']} cwd={meta['cwd']} brief={handed}")
    try:
        argv = build_argv(
            meta["partner"], spec, brief_text=arg_brief, cwd=Path(meta["cwd"]),
            sandbox=meta["sandbox"], model=meta.get("model"),
            unsafe_auto_approve=bool(meta.get("unsafe_auto_approve")),
            resolve_bin=True,
        )
    except OSError as e:
        update_meta(jdir, state="failed", ended=now_iso(), exit_code=None, error=f"could not launch: {e}")
        append_line(log, f"FAILED {now_iso()} {e}")
        post("job.failed", meta["room"], f"{meta['partner']} could not launch: {e}", sender="fleet-room",
             room=meta["room"], job=meta["job"], partner=meta["partner"])
        return 1

    stdin_src = open(brief_path, "rb") if brief_mode == "stdin" else subprocess.DEVNULL
    popen_kwargs: dict = {
        "stdin": stdin_src,
        "cwd": meta["cwd"],
        "env": child_env(include_fleet_vars=True),
    }
    if IS_WINDOWS:
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    try:
        out_path = jdir / "stdout.txt"
        err_path = jdir / "stderr.txt"
        with open(out_path, "wb") as out, open(err_path, "wb") as err:
            _chmod_owner(out_path, is_dir=False)
            _chmod_owner(err_path, is_dir=False)
            try:
                proc = subprocess.Popen(argv, stdout=out, stderr=err, **popen_kwargs)
            except OSError as e:
                update_meta(jdir, state="failed", ended=now_iso(), exit_code=None, error=f"could not launch: {e}")
                append_line(log, f"FAILED {now_iso()} {e}")
                post("job.failed", meta["room"], f"{meta['partner']} could not launch: {e}", sender="fleet-room",
                     room=meta["room"], job=meta["job"], partner=meta["partner"])
                return 1
            start_tok = process_start_time(proc.pid)
            update_meta(jdir, pid=proc.pid, pid_start_time=start_tok, started=now_iso(), brief_handed=handed)
            append_line(log, f"PID {proc.pid}")
            try:
                rc = proc.wait(timeout=int(meta["stop_minutes"]) * 60)
            except subprocess.TimeoutExpired:
                kill_process(proc.pid, start_tok)
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    append_line(log, f"WARN {now_iso()} pid {proc.pid} did not exit after kill")
                current = update_meta(jdir, state="timeout", ended=now_iso(), exit_code=None)
                if current.get("state") == "stopped":
                    return 3
                append_line(log, f"TIMEOUT {now_iso()} killed after {meta['stop_minutes']} min")
                post("job.timeout", meta["room"], f"{meta['partner']} hit the stop time ({meta['stop_minutes']} min) and was stopped",
                     sender="fleet-room", room=meta["room"], job=meta["job"], partner=meta["partner"])
                return 2
    finally:
        if stdin_src is not subprocess.DEVNULL:
            stdin_src.close()
    state = "done" if rc == 0 else "failed"
    current = update_meta(jdir, state=state, ended=now_iso(), exit_code=rc)
    if current.get("state") == "stopped":           # someone ran `stop` while we waited
        return 3
    append_line(log, f"DONE {now_iso()} exit={rc}")
    size = (jdir / "stdout.txt").stat().st_size
    read_cmd = f'"{sys.executable or "python"}" "{Path(__file__).resolve()}"' if IS_WINDOWS else f"{shlex.quote(sys.executable or 'python')} {shlex.quote(str(Path(__file__).resolve()))}"
    post(f"job.{state}", meta["room"], f"{meta['partner']} finished exit={rc}, {size} bytes of answer ({read_cmd} read {meta['room']} {meta['job']})",
         sender="fleet-room", room=meta["room"], job=meta["job"], partner=meta["partner"])
    return 0 if rc == 0 else 1


def stop_job(room: str, job: str, *, sender: str) -> None:
    jdir = job_dir(room, job)
    meta = refresh_state(jdir, read_json(jdir / "meta.json"))
    if meta["state"] != "running":
        print(f"{job} is {meta['state']}; nothing to stop")
        return
    meta = update_meta(jdir, preserve_stopped=False, state="stopped", ended=now_iso())
    for pid_key, tok_key in (("pid", "pid_start_time"), ("runner_pid", "runner_start_time")):
        pid = meta.get(pid_key)
        if pid:
            kill_process(int(pid), meta.get(tok_key))
    append_line(jdir / "run.log", f"STOPPED {now_iso()} by {sender}")
    post("job.stopped", room, f"{meta['partner']} stopped by {sender}", sender=sender, room=room, job=job, partner=meta["partner"])
    print(f"stopped {job}")


def list_jobs(room: str) -> list[dict]:
    rd = room_dir(room)
    out = []
    for meta_path in sorted((rd / "jobs").glob("*/meta.json")):
        if _is_link_or_reparse(meta_path):
            continue
        out.append(refresh_state(meta_path.parent, read_json(meta_path, {})))
    return out


def elapsed(meta: dict) -> str:
    start = meta.get("started") or meta.get("created")
    end = meta.get("ended")
    if not start:
        return "-"
    t0 = datetime.fromisoformat(start)
    t1 = datetime.fromisoformat(end) if end else datetime.now(t0.tzinfo)
    s = int((t1 - t0).total_seconds())
    return f"{s // 60}m{s % 60:02d}s"


# ----------------------------------------------------------------------------- commands

def cmd_open(a) -> None:
    ensure_home()
    tools_text()
    room = new_id("r")
    cwd = Path(a.cwd or os.getcwd()).resolve()
    if not cwd.is_dir():
        raise SystemExit(f"fleet-room: cwd does not exist: {cwd}")
    rd = assert_contained(rooms_dir(), rooms_dir() / room)
    ensure_dir(rd / "jobs")
    write_json(rd / "room.json", {"id": room, "name": a.name or room, "created": now_iso(),
                                  "opened_by": a.by, "cwd": str(cwd), "closed": None})
    post("room.opened", "all", f"room {room} ({a.name or room}) opened by {a.by}", sender=a.by, room=room)
    print(room)


def cmd_send(a) -> None:
    job = start_job(
        a.room, a.partner, Path(a.brief), cwd=Path(a.cwd) if a.cwd else None,
        stop_minutes=a.stop_minutes, sandbox=a.sandbox, model=a.model,
        loose=a.loose, no_tools=a.no_tools, sender=a.by,
        allow_writes=a.allow_writes, unsafe_auto_approve=a.unsafe_auto_approve,
    )
    print(job)


def cmd_spawn(a) -> None:
    partners = [p.strip() for p in a.partners.split(",") if p.strip()]
    if not partners:
        raise SystemExit("fleet-room: --partners needs at least one of claude, codex, grok")
    for p in partners:
        job = start_job(
            a.room, p, Path(a.brief), cwd=Path(a.cwd) if a.cwd else None,
            stop_minutes=a.stop_minutes, sandbox=a.sandbox, model=a.model,
            loose=a.loose, no_tools=a.no_tools, sender=a.by,
            allow_writes=a.allow_writes, unsafe_auto_approve=a.unsafe_auto_approve,
        )
        print(f"{p}\t{job}")


def cmd_status(a) -> None:
    if a.room:
        validate_id(a.room, "room id")
        rooms = [a.room]
    elif rooms_dir().exists():
        rooms = sorted(
            p.name for p in rooms_dir().glob("*")
            if ID_RE.fullmatch(p.name) and not _is_link_or_reparse(p) and (p / "room.json").exists()
        )
    else:
        rooms = []
    report = []
    for room in rooms:
        rd = room_dir(room)
        rj = read_json(rd / "room.json", {})
        jobs = list_jobs(room)
        if not a.all and not a.room:
            jobs = [j for j in jobs if j.get("state") == "running"]
            if not jobs and rj.get("closed"):
                continue
        report.append({"room": room, "name": rj.get("name"), "opened_by": rj.get("opened_by"), "closed": rj.get("closed"), "jobs": jobs})
    if a.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return
    if not report:
        print("no rooms" if not rooms else "nothing running")
        return
    for r in report:
        flag = "  CLOSED" if r["closed"] else ""
        rname = sanitize_terminal(str(r.get("name") or ""))
        rby = sanitize_terminal(str(r.get("opened_by") or ""))
        print(f"room {r['room']}  {rname}  by {rby}{flag}")
        if not r["jobs"]:
            print("    (no jobs)")
        for j in r["jobs"]:
            rc = "" if j.get("exit_code") is None else f" exit={j['exit_code']}"
            print(f"    {j['job']}  {j['partner']:<6} {j['state']:<8} {elapsed(j):>8}{rc}  pid={j.get('pid')}")


def cmd_wait(a) -> None:
    validate_id(a.room, "room id")
    if a.job:
        validate_id(a.job, "job id")
    deadline = time.monotonic() + a.timeout if a.timeout else None
    while True:
        jobs = list_jobs(a.room)
        if a.job:
            jobs = [j for j in jobs if j["job"] == a.job]
            if not jobs:
                raise SystemExit(f"fleet-room: no job {a.job} in {a.room}")
        running = [j for j in jobs if j["state"] in ("running", "queued")]
        if not running:
            bad = [j for j in jobs if j["state"] not in ("done",)]
            for j in jobs:
                print(f"{j['job']}\t{j['partner']}\t{j['state']}\texit={j.get('exit_code')}")
            raise SystemExit(0 if not bad else 2)
        if deadline and time.monotonic() > deadline:
            print(f"still running: {', '.join(j['job'] for j in running)}")
            raise SystemExit(3)
        time.sleep(2)


def cmd_read(a) -> None:
    jdir = job_dir(a.room, a.job)
    which = "stderr.txt" if a.stderr else "stdout.txt"
    p = assert_contained(jdir, jdir / which)
    if not p.exists():
        return
    if _is_link_or_reparse(p):
        raise SystemExit(f"fleet-room: refusing symlink/reparse output file: {p}")
    text = p.read_text(encoding="utf-8", errors="replace")
    sys.stdout.write(text if a.raw else sanitize_terminal(text))


def cmd_stop(a) -> None:
    stop_job(a.room, a.job, sender=a.by)


def cmd_close(a) -> None:
    rd = room_dir(a.room)
    for j in list_jobs(a.room):
        if j["state"] == "running":
            stop_job(a.room, j["job"], sender=a.by)
    rj = read_json(rd / "room.json")
    rj["closed"] = now_iso()
    write_json(rd / "room.json", rj)
    post("room.closed", "all", f"room {a.room} closed by {a.by}", sender=a.by, room=a.room)
    print(f"closed {a.room}")


def cmd_rooms(a) -> None:
    if not rooms_dir().exists():
        print("no rooms")
        return
    for p in sorted(rooms_dir().glob("*")):
        if not ID_RE.fullmatch(p.name) or _is_link_or_reparse(p):
            continue
        rj = read_json(p / "room.json")
        if not rj:
            continue
        n = len(list((p / "jobs").glob("*")))
        state = "closed" if rj.get("closed") else "open"
        rname = sanitize_terminal(str(rj.get("name") or ""))
        rby = sanitize_terminal(str(rj.get("opened_by") or ""))
        print(f"{rj['id']}  {state:<6} {n:>3} jobs  {rname}  by {rby}  {rj['created']}")


def cmd_say(a) -> None:
    if a.to != "all":
        room_dir(a.to)
    m = post("say", a.to, a.text, sender=a.by, room=None if a.to == "all" else a.to)
    print(m["id"])


def cmd_inbox(a) -> None:
    targets = [a.room] if a.room else ["all"]
    msgs = []
    for t in targets:
        msgs.extend(read_inbox(a.reader, t, mark=not a.peek))
    if not msgs:
        print("no new messages")
        return
    for m in msgs:
        print(format_msg(m))


def cmd_watch(a) -> None:
    target = a.room or "all"
    validate_id(target, "inbox target")
    deadline = time.monotonic() + a.timeout if a.timeout else None
    while True:
        msgs = read_inbox(a.reader, target, mark=True)
        if msgs:
            for m in msgs:
                print(format_msg(m), flush=True)
            if not a.follow:
                return
        if deadline and time.monotonic() > deadline:
            raise SystemExit(3)
        time.sleep(1)


def cmd_ping(a) -> None:
    """One one-line call to each partner, in the foreground, with a short timeout. Not a build."""
    table = partners_table()
    partners = [p.strip() for p in a.partners.split(",")] if a.partners else list(table)
    scratch = ensure_dir(ensure_home() / "ping")
    out_all = 0
    for p in partners:
        if p not in table:
            print(f"{p:<11} UNKNOWN")
            out_all = 1
            continue
        validate_id(p, "partner name")
        spec = table[p]
        reason = not_ready_reason(p, spec)
        if reason:
            print(f"{p:<11} OUT   {sanitize_terminal(reason)}")
            out_all = 1
            continue
        want = f"{p.upper()} FLEET ROOM OK"
        brief = (f"Order: reply with exactly this line and nothing else: {want}\n"
                 f"Owner quote: \"Confirm partner connectivity with fleet-room ping.\"\n"
                 f"Stop time: {PING_TIMEOUT_SEC} seconds\nResult file: none, answer in your reply\nRow: fleet-room PING\n")
        if p == "grok":
            brief += GROK_CLOSING_LINE + "\n"
        bfile = assert_contained(scratch, scratch / f"{p}.md")
        write_text_private(bfile, brief)
        brief_mode = spec.get("brief", "stdin")
        arg_brief = "" if brief_mode == "stdin" else brief_pointer(bfile, len(brief))
        t0 = time.monotonic()
        try:
            argv = build_argv(
                p, spec, brief_text=arg_brief, cwd=scratch, sandbox="read-only",
                model=None, unsafe_auto_approve=False, resolve_bin=True,
            )
            stdin_src = open(bfile, "rb") if brief_mode == "stdin" else subprocess.DEVNULL
            try:
                res = subprocess.run(
                    argv, stdin=stdin_src, capture_output=True, cwd=str(scratch),
                    env=child_env(include_fleet_vars=True), timeout=PING_TIMEOUT_SEC,
                )
            finally:
                if stdin_src is not subprocess.DEVNULL:
                    stdin_src.close()
        except subprocess.TimeoutExpired:
            print(f"{p:<11} OUT   no answer in {PING_TIMEOUT_SEC}s")
            post("partner.out", "all", f"{p} did not answer the ping in {PING_TIMEOUT_SEC}s", sender="fleet-room", partner=p)
            out_all = 1
            continue
        except OSError as e:
            print(f"{p:<11} OUT   could not launch: {sanitize_terminal(str(e))}")
            post("partner.out", "all", f"{p} could not launch: {e}", sender="fleet-room", partner=p)
            out_all = 1
            continue
        text = sanitize_terminal(res.stdout.decode("utf-8", errors="replace")).strip()
        err = sanitize_terminal(res.stderr.decode("utf-8", errors="replace")).strip()
        ok = want in text
        secs = int(time.monotonic() - t0)
        last = text.splitlines()[-1][:80] if text else err[-120:]
        print(f"{p:<11} {'UP ' if ok else 'OUT'}   {secs}s exit={res.returncode}  {last}")
        if not ok:
            post("partner.out", "all", f"{p} answered but not with the expected line (exit {res.returncode})", sender="fleet-room", partner=p)
            out_all = 1
    raise SystemExit(out_all)


def cmd_routing(a) -> None:
    """Summarize partner auth/provider configuration without printing URLs, commands, or local paths."""
    allowed_count = len(child_env(include_fleet_vars=True))
    total_count = len(os.environ)
    print(f"Environment isolation: minimal allowlist ({allowed_count} of {total_count} host vars passed to partners)")
    print()

    claude_settings = read_json(Path.home() / ".claude" / "settings.json", {}) or {}
    cenv = claude_settings.get("env") or {}
    print("claude: provider=anthropic-cli")
    print(f"  settings present: {'yes' if bool(claude_settings) else 'no'}"
          f"   custom base_url: {'yes' if bool(cenv.get('ANTHROPIC_BASE_URL')) else 'no'}"
          f"   apiKeyHelper: {'yes' if bool(claude_settings.get('apiKeyHelper')) else 'no'}")

    auth = read_json(Path.home() / ".codex" / "auth.json", {}) or {}
    try:
        cfg = (Path.home() / ".codex" / "config.toml").read_text(encoding="utf-8")
    except OSError:
        cfg = ""
    provider = re.search(r'^\s*model_provider\s*=\s*"([^"]+)"', cfg, re.M)
    has_base_url = bool(re.search(r'^\s*base_url\s*=', cfg, re.M))
    print(f"codex: provider={provider[1] if provider else 'openai'}"
          f"   auth_mode={auth.get('auth_mode') or 'unknown'}")
    print(f"  api key stored: {'yes' if auth.get('OPENAI_API_KEY') else 'no'}"
          f"   custom base_url: {'yes' if has_base_url else 'no'}"
          f"   default model: {CODEX_MODEL}")

    gauth = Path.home() / ".grok" / "auth.json"
    print(f"grok: provider=xai-cli   configured: {'yes' if gauth.exists() else 'no'}")

    print(f"antigravity: provider=google-agy   default model: {ANTIGRAVITY_MODEL}")

    selected, has_creds = gemini_auth()
    state = "ready" if (selected == "oauth-personal" and has_creds) else "refused (requires oauth-personal sign-in)"
    print(f"gemini: provider=google-gemini-cli   auth={selected}   configured: {'yes' if has_creds else 'no'}   status={state}")


def cmd_tools(a) -> None:
    sys.stdout.write(tools_text())


def cmd_brief_template(a) -> None:
    sys.stdout.write(BRIEF_TEMPLATE)


def cmd_run_internal(a) -> None:
    raise SystemExit(run_job(Path(a.jobdir)))


# ----------------------------------------------------------------------------- cli

def default_sender() -> str:
    return os.environ.get("FLEET_ROOM_SESSION") or os.environ.get("FLEET_ROOM_READER") or "anon"


def main(argv=None) -> None:
    p = argparse.ArgumentParser(prog="fleet-room", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    who = dict(default=default_sender(), help="who is acting (session name); default FLEET_ROOM_SESSION or 'anon'")

    s = sub.add_parser("open", help="open a room; prints its id")
    s.add_argument("--name"); s.add_argument("--cwd"); s.add_argument("--by", **who); s.set_defaults(fn=cmd_open)

    def dispatch_args(s):
        s.add_argument("--brief", required=True, help="brief file (python fleet_room.py brief-template)")
        s.add_argument("--cwd", help="where the partner works; default the room's cwd")
        s.add_argument("--stop-minutes", type=int, default=DEFAULT_STOP_MINUTES)
        s.add_argument("--sandbox", default=DEFAULT_SANDBOX,
                       help="Codex sandbox: read-only (default), workspace-write (needs --allow-writes), danger-full-access (needs --unsafe-auto-approve)")
        s.add_argument("--allow-writes", action="store_true",
                       help="allow workspace-write sandbox mode for partners that support it")
        s.add_argument("--unsafe-auto-approve", action="store_true",
                       help="opt in to partner bypass-approval flags (or set FLEET_ROOM_ALLOW_UNSAFE=1)")
        s.add_argument("--model", help="model for claude, codex, antigravity or gemini")
        s.add_argument("--loose", action="store_true", help="skip the four-field and Row check")
        s.add_argument("--no-tools", action="store_true", help="do not prepend the tools block")
        s.add_argument("--by", **who)

    s = sub.add_parser("send", help="hand a brief to one partner in the background; prints the job id")
    s.add_argument("room"); s.add_argument("partner", help="claude, codex, grok, antigravity or gemini"); dispatch_args(s); s.set_defaults(fn=cmd_send)

    s = sub.add_parser("spawn", help="hand the same brief to several partners at once")
    s.add_argument("room"); s.add_argument("--partners", default="claude,codex,grok,antigravity"); dispatch_args(s); s.set_defaults(fn=cmd_spawn)

    s = sub.add_parser("status", help="jobs and their state")
    s.add_argument("room", nargs="?"); s.add_argument("--all", action="store_true"); s.add_argument("--json", action="store_true"); s.set_defaults(fn=cmd_status)

    s = sub.add_parser("wait", help="block until the room's jobs (or one job) finish; exit 0 all done, 2 a failure, 3 timeout")
    s.add_argument("room"); s.add_argument("--job"); s.add_argument("--timeout", type=int); s.set_defaults(fn=cmd_wait)

    s = sub.add_parser("read", help="print a job's answer")
    s.add_argument("room"); s.add_argument("job"); s.add_argument("--stderr", action="store_true")
    s.add_argument("--raw", action="store_true", help="print raw output without stripping terminal control sequences")
    s.set_defaults(fn=cmd_read)

    s = sub.add_parser("stop", help="stop one job (only the process this room started)")
    s.add_argument("room"); s.add_argument("job"); s.add_argument("--by", **who); s.set_defaults(fn=cmd_stop)

    s = sub.add_parser("close", help="stop the room's running jobs and mark it closed")
    s.add_argument("room"); s.add_argument("--by", **who); s.set_defaults(fn=cmd_close)

    s = sub.add_parser("rooms", help="list rooms"); s.set_defaults(fn=cmd_rooms)

    s = sub.add_parser("say", help="post a message to a room, or to all")
    s.add_argument("to"); s.add_argument("text"); s.add_argument("--from", dest="by", **who); s.set_defaults(fn=cmd_say)

    s = sub.add_parser("inbox", help="new messages since this reader last looked")
    s.add_argument("--room", help="a room's inbox; default the shared 'all' inbox")
    s.add_argument("--as", dest="reader", default=default_sender(), help="reader name; each reader has its own cursor")
    s.add_argument("--peek", action="store_true", help="do not move the cursor"); s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("watch", help="block until a new message arrives, print it")
    s.add_argument("--room"); s.add_argument("--as", dest="reader", default=default_sender())
    s.add_argument("--timeout", type=int); s.add_argument("--follow", action="store_true", help="keep printing"); s.set_defaults(fn=cmd_watch)

    s = sub.add_parser("ping", help="one line to each partner; UP or OUT")
    s.add_argument("--partners"); s.set_defaults(fn=cmd_ping)

    sub.add_parser("tools", help="print the tools block every partner gets").set_defaults(fn=cmd_tools)
    sub.add_parser("routing", help="which account and model each partner runs on; nothing is launched").set_defaults(fn=cmd_routing)
    sub.add_parser("brief-template", help="print the brief shape").set_defaults(fn=cmd_brief_template)

    s = sub.add_parser("_run"); s.add_argument("jobdir"); s.set_defaults(fn=cmd_run_internal)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
