# Fleet Room

**Run a team of AI coding agents on one project—with real stop times, real diffs, and zero "trust me, it's done" guesswork.**

## Why This Exists

Anyone building software with AI coding tools knows the pain: one model hallucinates a fix, breaks half the repo, burns hours and tokens, and cheerfully tells you "done" when nothing was actually verified.

Fleet Room was built to fix that exact problem. Instead of trusting one model's word, you hand a structured brief to **Claude**, **Codex**, **Grok**, **Antigravity**, or **Gemini** in parallel—using the CLIs you already pay for—give every run a hard stop timer, and cross-check every answer before you accept a line of code.

## How It Works

- Runs your own already-installed, signed-in CLIs (`claude`, `codex`, `grok`, `agy`, `gemini`) with a **minimal environment allowlist** so unrelated API keys, cloud credentials, and routing overrides are not forwarded to partner processes (OS user-profile directories such as `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, and XDG paths are still forwarded so those CLIs can read their own saved logins).
- **Sandboxing honesty:** The `--sandbox` setting (`read-only` / `workspace-write` / `danger-full-access`) is wired into the `codex` CLI command only. `claude`, `grok`, `antigravity`, and `gemini` run with your own CLI settings and permission defaults unless you explicitly pass `--unsafe-auto-approve` (or set `FLEET_ROOM_ALLOW_UNSAFE=1`). Write access (`--allow-writes`) and bypass flags require explicit opt-in.
- Supports multiple rooms, parallel fan-out (`spawn`), room-scoped inboxes with per-reader cursors (`say`, `inbox`, `watch`), a configurable free-RAM guard (`FLEET_ROOM_MIN_FREE_GB`, default `2` GB; warns and proceeds if memory cannot be read on an unsupported platform), and file-based brief handoff (no raw brief text in process arguments).
- Pure Python standard library only. Works on Windows, Linux, and macOS.

## Quick Setup (3 Steps)

1. **Clone and check Python 3.10+:**
   ```bash
   git clone https://github.com/stinger-industries/fleet-room.git
   cd fleet-room
   python fleet_room.py routing
   ```
2. **Open a room and create a brief:**
   ```bash
   python fleet_room.py open --name "my task" --cwd /path/to/repo
   python fleet_room.py brief-template > brief.md
   ```
3. **Send a job and wait for the result:**
   ```bash
   python fleet_room.py send <room-id> claude --brief brief.md --stop-minutes 20
   python fleet_room.py wait <room-id>
   python fleet_room.py read <room-id> <job-id>
   ```
   By default, briefs must include `Order:`, `Owner quote:`, `Stop time:`, `Result file:`, and exactly one `Row: <package> <row id>` line (see `python fleet_room.py brief-template`). Pass `--loose` to skip that format check.
   State is stored under `~/fleet-rooms` (override with `FLEET_ROOM_HOME`). Free memory must be at least `2` GB by default (override with `FLEET_ROOM_MIN_FREE_GB`).

## Security & Scope

Fleet Room is a **single-user local desktop developer tool** designed to run under your own user account on your own machine—not on shared multi-user servers or public hosts. See [SECURITY.md](SECURITY.md) for boundaries.

## Run Tests

Fake partners stand in for the real CLIs so no quota is used:

```bash
python -m unittest tests.test_fleet_room -v
```

---

*Built as part of the open tooling behind **Forge** — if you want the full multi-agent workbench with built-in verification and cross-session memory, you can try Forge free with your own API key.*
