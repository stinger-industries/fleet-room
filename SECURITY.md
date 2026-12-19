# Security & Distribution Boundaries

Fleet Room is a **single-user local desktop developer tool**, not a multi-tenant service or shared-server daemon.

- **Single-user machine assumption:** Run Fleet Room under your own OS user account in a private local directory (`~/fleet-rooms` or a private `FLEET_ROOM_HOME`). Do not point `FLEET_ROOM_HOME` at a shared multi-user drive or world-writable folder.
- **Actual sandboxing scope:** The `--sandbox` option (`read-only`, `workspace-write`, `danger-full-access`) is wired into the `codex` CLI command only. `claude`, `grok`, `antigravity`, and `gemini` run under the user's own CLI permission settings. Write modes (`--allow-writes`) and bypass flags (`--unsafe-auto-approve` / `FLEET_ROOM_ALLOW_UNSAFE=1`) require explicit opt-in.
- **Minimal environment allowlist:** Child partner processes receive only an explicit allowlist of required OS and `FLEET_ROOM_*` variables—unrelated API keys and cloud credentials in your shell are not forwarded. Because CLI logins live in user-profile folders, `HOME`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, and XDG directories are still passed through, so a partner process can access files your user account can read unless restricted by that CLI's own sandbox.
- **No network listener:** Fleet Room opens no network ports and bundles no API keys.

## Reporting a Vulnerability

Please report security issues privately through GitHub Security Advisories:
https://github.com/stinger-industries/fleet-room/security/advisories/new
