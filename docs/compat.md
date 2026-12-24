# Backend compatibility matrix

This matrix is the provenance for packaged CLI/profile behaviour. `unverified` means the
flags were read from the local `--help` output but no live end-to-end capture exists yet.

| Profile | Binary | New turn | Resume | Parser | Status |
|---|---|---|---|---|---|
| `codex` | `codex` | verified from captured JSONL | unverified | `codex_jsonl` | partially verified |
| `claude` | `claude` | unverified | unverified | `claude_stream_json` | flags verified, OAuth capture pending |
| `gemini` | `gemini` | unverified | unverified | `gemini_stream_json` | flags verified, turn shape pending |
| `qwen` | `qwen` | unverified | unverified | `qwen_stream_json` | flags verified, turn shape pending |
| `opencode` | `opencode` | verified from captured JSONL | unverified | `opencode_json` | partially verified |
| `agy` | `agy` | verified from captured result event | unverified | `agy_stream_json` | partially verified |
| `workbuddy` | `workbuddy` | unverified | unverified | `claude_stream_json` | desktop bridge |
| `qoder` | `ai-driver` | unverified | unverified | `claude_stream_json` | desktop bridge |
| `zcode` | `ai-driver` | unverified | unverified | `claude_stream_json` | desktop bridge |
| `autoclaw` | `ai-driver` | unverified | unverified | `claude_stream_json` | desktop bridge |

## Safety notes

- Packaged profiles are approval-required by default. Permissive/YOLO flags live in
  `unsafe_auto` and require `ONECHAT_ALLOW_UNSAFE=1`.
- CLI children receive a minimal environment by default; set `inherit_env: true` on an
  executor when a backend truly needs the full parent environment.
- Re-capture fixtures with `scripts/capture_cli.py` after any upstream CLI upgrade.

## Transport diagnostics and CLI classification

- Diagnostic errors additionally mask configured secrets, sensitive headers and values,
  email addresses, and home-directory usernames. Public text retains the existing
  conservative redaction rules.
- API transport failures expose optional error categories and hints. Proxy authentication
  uses the configurable 300-second cooldown without increasing strikes. HTML proxy or
  WAF responses and pre-send transient failures do not set cooldowns.
- CLI classification checks parsed errors and stderr for WAF responses and local desktop
  failures before matching authentication or quota patterns. Inactivity timeouts retain
  the timeout policy. CLI execution does not retry automatically.
- These behaviors are covered by offline tests. Live provider behavior was not verified.
