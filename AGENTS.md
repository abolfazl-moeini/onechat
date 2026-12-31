# AGENTS.md

Guidance for coding agents working on `onechat`. Keep it current when architecture,
routing policy, security boundaries, or release rules change.

## Project

`onechat` is a Python 3.12+ CLI/SDK that keeps one conversation alive across AI backend
switches. It detects quota/auth/timeout failures, cools a backend down, generates a bounded
handoff (summary + recent turns + Git state), and continues on the next available CLI or
OpenAI-compatible API. Distribution name: `onechat-cli`; import package: `onechat`.

## Commands

```bash
uv sync --locked
uv run pytest -q                 # default suite; live tests are deselected by marker
uv run pytest -q -m live         # requires real CLIs/network and explicit credentials
uv run ruff check .
uv run ruff format --check .
uv lock --check
uv build                         # wheel + sdist
uv run onechat doctor
uv run onechat explain "your prompt" --workdir .
```

`tests/conftest.py` isolates `HOME`/config env vars and disables the network for the default
suite. Never make the default suite depend on a developer's real `~/.onechat` state.

## Custom MCP → Gemini (TL;DR)

- **Server entrypoint:** `onechat mcp --allow-root <dir> [--allow-root <dir2>] [--default-workdir <dir>] [--config <yaml>] [--timeout 300]` (local `stdio` JSON-RPC; no port/OAuth).
- **`Gemini.app` import path:** **Settings → Connected Apps → Custom Apps → Add custom app → Local MCP → Import JSON Config** with:
  ```json
  {"mcpServers":{"onechat":{"command":"/abs/path/to/onechat","args":["mcp","--allow-root","/abs/projects","--default-workdir","/abs/projects"],"env":{"ONECHAT_ALLOW_UNSAFE":"1"}}}}
  ```
- **GUI `PATH` gotcha:** Always put the absolute binary path (`which onechat` / `(Get-Command onechat).Source`) in `"command"` — GUI apps often omit `~/.local/bin`. Omit `ONECHAT_ALLOW_UNSAFE` if read-only/chat only; set `"1"` only when unattended `capability="code"` edits are intended.
- **Gemini CLI:** Same `mcpServers` block in `~/.gemini/settings.json` (or `gemini mcp add onechat -- "$(which onechat)" mcp --allow-root ...`).
- **5 MCP tools:** `onechat_ask`, `onechat_sessions_list`, `onechat_session_show`, `onechat_executors_list`, `onechat_explain`. Every `workdir` is fail-closed against `--allow-root`; `session_id` and `new_session` are mutually exclusive.
- **Smoke test:** `printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"smoke","version":"1.0"}}}\n' | uv run onechat mcp --allow-root "$PWD"`

## Architecture map

| Module | Responsibility |
|---|---|
| `contracts.py` | Public Pydantic models/protocols (`ExecutorSpec`, `TimeWindow`, `Need` lives in selector, `TurnRequest/Result`, `Reply`, `Stop`) |
| `config.py` | `defaults.yaml` + user merge, packaged CLI profile registry, strict validation |
| `selector.py` / `scoring.py` | Pure routing: tier, role/model/skill/cost filters, skill detection, scoring, alias canonicalization |
| `quota.py` / `store.py` | Atomic usage reservations, rolling limits, cooldowns; SQLite WAL persistence, leases, turns, usage |
| `router.py` / `router_helpers.py` | Turn lifecycle, failover, lease renewal/fencing, request construction, compaction, benchmark promotion |
| `handoff.py` | Bounded handoff briefs, API message history, compaction |
| `executors/` | `process.py` subprocess lifecycle; `cli.py` profile argv; `api.py` OpenAI streams; `gemini_desktop/` cross-platform native Gemini Desktop (macOS AX / Windows UIA); `web_app/` local Chrome Native Messaging bridge and MV3 extension; parsers |
| `sdk.py` | `OneChatClient` / `Session` public API |
| `cli.py`, `cli_repl.py`, `cli_doctor.py` | Typer entry points, REPL, diagnostics |
| `mcp_server.py` | Zero-dep stdio MCP server (`initialize`/`tools/list`/`tools/call`) for `Gemini.app` and local MCP clients |
| `benchmark.py` | Proxy health probes and circuit overrides |
| `gitstate.py` | Sandboxed `git status`/diff-stat capture |
| `redact.py` | Provider-token and configured-value redaction |

## Non-negotiable invariants

1. **One writer per session.** Lease acquisition/renewal is CAS-based; every turn/summary/
   native-session write is owner-checked (`LeaseLost`). Lease loss must cancel an in-flight
   executor and reject deletion of actively leased sessions.
2. **Quota accounting is atomic.** Reserve an RPM/RPD slot before dispatch, finalize or
   release it after. Cooldown updates use one `BEGIN IMMEDIATE` transaction and never shorten
   an existing cooldown. A sole usable executor is not cooled for a statistical failure.
3. **Hard skill gates fail closed.** `only_skills`/`exclude_skills` are enforced in selection,
   retry eligibility, and sole-usable calculations. Reject null/blank gates, unknown config
   fields, and malformed skill collections; never silently normalize them to "unrestricted".
   `active_windows` / `inactive_windows` (`TimeWindow`) on `ExecutorSpec` are evaluated strictly
   against the configured IANA timezone (default `UTC`) using `ZoneInfo`, independent of host local time.
4. **Compaction never lies.** Only advance `summary_upto` over content actually represented
   in an accepted, non-blank summary. Refuse truncated/oversized summaries.
5. **Budgets are hard.** `brief_max_chars` bounds the handoff body (the current user prompt
   is separate); `api_messages` bounds total content. Do not add unbounded context paths.
6. **Subprocesses die as a group.** Timeout, cancellation, and parser/pump failure must
   terminate the whole process group (SIGTERM then SIGKILL), never leave descendants running.
7. **Secrets stay out of persistence/logs.** CLI children get a minimal environment;
   `inherit_env: true` is an explicit opt-in. Redact errors, tool events, run IDs, and stored
   text with the executor/store redactor. SQLite directory/files are `0700`/`0600`.
   Conversation storage is plaintext — document that honestly.
8. **Pinned requests stay pinned.** With `allow_fallback=False`, a model/executor pin must
   never route to another backend. Benchmark promotion must respect effective capability,
   tier, family, cost, role, and skill eligibility.
9. **Benchmarks probe the real backend.** Targets must be API/proxy-backed with matching
   model and the exact scheme/host/port/path-prefix endpoint. Health must not describe a
   backend that was not probed.
10. **Release artifacts are complete.** Wheel and sdist include the full `LICENSE` and no
    `.DS_Store`/scratch files; publishing is gated on tests, tag==version, artifact checks,
    and a clean-install smoke test. GitHub Actions are pinned to full commit SHAs.
11. **Web app access stays local and chat-only.** The `web_app` executor sends prompts only
    through the private local bridge to the supported browser extension. It never receives
    workspace bootstrap, Git state, or workspace handoff context; state directories must
    remain private and outside workdirs. The extension must not bypass login, CAPTCHA, or
    human verification, and must keep host permissions limited to its four configured sites.

## Configuration and profiles

- Shipped `defaults.yaml` must match programmatic defaults; parity is tested.
- Packaged CLI profiles are approval-required by default. Permissive flags belong in
  `unsafe_auto` and are enabled only with `ONECHAT_ALLOW_UNSAFE=1`.
- `reasoning_effort` is CLI-only; API executors reject it. OpenCode models get a `#effort`
  variant only when the model does not already carry one.
- Update `docs/compat.md` when a profile/parser changes. Recapture fixtures with
  `scripts/capture_cli.py`; never commit raw credentials or unsanitized environment values.
- Gemini Desktop uses one composer lock per private state directory and caches compiled helper
  binaries in a separate OS-private cache directory (`default_helper_cache_dir`). Reject
  state/cache overlap with workdir or connected mounts, keep native account, conversation and
  folder checks on both platforms, and refuse concurrent `code` fallback when a dispatched turn's
  stop cannot be confirmed (`transport_hint="unconfirmed_stop"`). Only a verified backup card
  may be dismissed by the executor. IPC files are plaintext and cleanup is per turn.
- API `base_url` must be HTTPS except loopback HTTP (or explicit
  `ONECHAT_ALLOW_INSECURE_HTTP=1`).

## Testing expectations

- Follow red → green: add the failing regression test before the fix.
- Put shared fakes in `tests/fakes.py`; captured CLI streams in `tests/fixtures/cli/<profile>/`.
- Exercise failure paths, not just success: lease loss, parser exceptions, blank summaries,
  malformed gates, mid-stream API errors, cooldown races, and symlink/path escapes.
- Keep the suite fast and hermetic; mark truly live checks with `@pytest.mark.live`.
- Run `ruff check`, `ruff format --check`, and the full default suite before committing.

## Style and compatibility

- Ruff: line length 100, target Python 3.12; imports sorted; `B`/`SIM`/`UP` rules enabled.
- Pydantic v2 models; no shell interpolation in executor argv; parameterized SQL only.
- Keep the public surface stable: `AsfClient` remains an alias of `OneChatClient`,
  `Need`/`TurnRequest`/`TurnResult`/`Reply` shapes are SDK contracts.
- Prefer extending the module that owns an invariant over adding a parallel mechanism.

## Release

- Version lives in `pyproject.toml` and is checked against the release tag.
- Publishing uses PyPI Trusted Publishing via `.github/workflows/publish.yml`.
- Verify `uv lock --check`, `uv build`, artifact contents, and a clean wheel install before
  publishing.
