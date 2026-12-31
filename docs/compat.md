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
| `gemini_desktop` | `Gemini.app` / `Gemini.exe` | verified (macOS AX); experimental (Windows UIA) | verified (macOS); pending (Windows) | native AX/UIA + `.onechat-gemini-ipc` | Task Mode desktop backend |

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
- API transport failures expose optional error categories and hints. An explicit HTTP
  response status takes precedence over status codes quoted in error bodies. Proxy
  authentication uses the configurable 300-second cooldown without increasing strikes.
  HTML proxy or WAF responses (requiring HTML document/challenge markers, not bare words
  or tag names inside JSON text) and pre-send transient failures set no cooldown. Evicted
  API clients after pre-send connection errors are closed promptly; provider timeouts keep
  the active client. Loopback addresses alone do not mark a proxy failure as CDP-structural.
- CLI classification checks parsed errors and stderr for WAF responses, proxy 407 auth
  failures (using the proxy cooldown rather than 24h account auth), local desktop
  failures, and provider-level `model_unavailable` / `provider.no-route` errors (cooling
  only the affected executor for `error_cooldown_s` without propagating to sibling
  executors, while sparing a sole usable executor) before matching authentication or
  quota patterns. Inactivity timeouts retain
  the timeout policy. `CliExecutor` itself does not retry automatically; `Router` retries a
  failed native session once on `stale_session` and retries Codex `plugin_mcp_auth` once
  with isolated apps/plugins when no assistant text or tool event was produced.
- Diagnostic (`parsed.error` + `stderr`) quota and auth signals take precedence over
  `context_overflow`/`billing_credits` derived from `stdout` lines, so rate limits are not
  masked by unrelated stdout content. Handoff escaping removes OSC, CSI, DCS/APC and C0/C1
  control characters while keeping newlines and tabs.
- These behaviors are covered by offline tests. Live provider behavior was not verified.

## Claude-family parser

Error subtypes and short recognized failure results are treated as errors. Child events
cannot replace the parent session or contribute parent text and usage. Existing captured
Claude, Qwen, and Gemini fixtures are covered by the offline parser suite.

## Codex resume option order

The profile places exec options before resume. Local Codex 0.179.0 help was checked.
Live resume remains unverified. Approval policy defaults are unchanged.

## Prompt transport and isolation

A local Codex 0.179.0 ephemeral, read-only new turn accepted stdin with the explicit
`-` prompt marker and returned PONG. Large Codex prompts therefore use this path.
Live resume was not verified. The Claude stream-json capture exited with an authentication
error, so Claude stdin remains disabled. Claude MCP isolation is opt-in and uses
`--strict-mcp-config` and `ENABLE_CLAUDEAI_MCP_SERVERS=false`.
