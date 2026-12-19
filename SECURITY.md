# Security & Distribution Boundaries

Fleet Room is a **single-user local desktop developer tool**, not a multi-tenant service or shared-server daemon.

- **Single-user machine assumption:** Run Fleet Room under your own OS user account in a private local directory (`~/.fleet-room` or a private `FLEET_ROOM_HOME`). Do not point `FLEET_ROOM_HOME` at a shared multi-user drive or world-writable folder.
- **Safe defaults:** Partner launches default to read-only / approval-gated mode. Write access (`--allow-writes`) and bypass flags (`--unsafe-auto-approve` / `FLEET_ROOM_ALLOW_UNSAFE=1`) require explicit opt-in.
- **Minimal environment allowlist:** Child partner processes receive only an explicit allowlist of required OS and `FLEET_ROOM_*` variables—unrelated API keys and cloud credentials in your shell are not forwarded.
- **No network listener:** Fleet Room opens no network ports and bundles no API keys.
