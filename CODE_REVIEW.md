# onechat v0.3.0 — Comprehensive Code Review

**Review date:** 2026-11-29

**Reviewed commit:** `85193c0` (`feat(routing): hard skill gates, tier max escalation, and per-executor effort`)

**Package version:** `0.3.0`

**Scope:** All production Python modules, packaged YAML profiles/defaults, tests, CI/release workflows, packaging configuration, README, and fixture-capture tooling.

## 1. Executive summary

onechat has a sound architectural core: a persistent SQLite ledger, a selector that separates routing policy from executors, native-session resume with cross-backend handoff, structured CLI/API adapters, and a broad automated test suite. The current v0.3.0 routing changes are directionally correct and are applied consistently across normal selection, retry eligibility, and sole-usable calculations.

The project is **not release-ready in its current state**. The most important risks are:

1. **Unsafe default execution permissions** in several packaged coding-CLI profiles.
2. **Repository-controlled Git configuration execution** during workspace-state capture.
3. **Session lease and cooldown races** that can violate continuity and accounting invariants.
4. **Subprocess lifecycle defects** that can leave coding agents running after timeout/cancellation or misreport parser failures.
5. **Compaction that can silently discard conversation content** while marking it summarized.
6. **Fail-open paths in the new hard skill gates** when configuration or caller input is malformed.
7. **Plaintext conversation storage with permissive default file modes** and incomplete secret redaction.
8. **Release/compliance gaps:** incomplete MIT license, artifacts containing `.DS_Store`, and publishing without CI/package gates.

No confirmed Critical issue was found, but the High findings below should be treated as release blockers.

---

## 2. Method and verification receipts

### Review method

- Traced selection, tier resolution, request construction, executor invocation, persistence, quota accounting, handoff/compaction, and CLI/SDK entry points.
- Reviewed current v0.3.0 changes in `85193c0`, not only the previous tagged baseline.
- Ran static checks, the full non-live test suite, package builds, artifact inspection, and focused adversarial probes.
- Used temporary directories/databases for probes. The final full-suite verification used an isolated `HOME`.

### Verification results

| Check | Result |
|---|---|
| `uv run pytest -q` | **388 passed, 4 skipped, 2 deselected** |
| Full suite with isolated `HOME` | **388 passed, 4 skipped, 2 deselected** |
| `uv run ruff check .` | Passed |
| `uv run ruff format --check .` | Passed; 54 files formatted |
| `uv lock --check` | Passed; 31 packages |
| `uv pip check` | Passed; 29 installed packages compatible |
| `uv build` | Built wheel and sdist successfully |
| Source line coverage | **93%** — 2,649 statements, 179 missed |
| Wheel entry point/package data | Present |
| Wheel/sdist license file | **Missing** |
| Wheel/sdist Finder metadata | **Contains `onechat/.DS_Store`** |

### Focused probes performed

- A newly created SQLite database had mode `0644` under a standard `022` umask.
- Two concurrent sessions both passed an `rpm=1` check and dispatched concurrently.
- A 150-character handoff budget produced an 864-character brief.
- A malformed `only_skill` key was silently ignored; invalid `Need.skills` input became an empty tuple.
- Structural task detection returned no PHP skill for `Audit Plugin.php`.
- `allow_fallback=False --model wanted-model` returned a nonmatching model when no skills were present.
- `deepswe` plus a `max_keywords` match resolved to `HIGH`, not `MAX`.
- Ephemeral `ask_once()` removed session/turn rows but retained a usage row.
- Adversarial probes also confirmed Git `core.fsmonitor` execution, stale environment-session inheritance, parser/process lifecycle failures, Codex warning poisoning, API retry/redaction edge cases, and cross-process cooldown races.

---

## 3. Architecture and critical invariants

The intended architecture is appropriate for the problem:

- **`Router`** owns turn lifecycle, failover, leases, and session continuity.
- **`selector`/`scoring`** own pure tier, capability, cost, role, model, and skill decisions.
- **`Store`** owns sessions, turns, native-session mappings, usage, cooldowns, and overrides.
- **`QuotaBook`** owns rolling limits and failure cooldown policy.
- **`handoff`** owns bounded continuation context and compaction.
- **Executors** translate a common `TurnRequest` into CLI subprocesses or OpenAI-compatible API streams.
- **CLI/SDK** are thin public entry points.

The invariants that must hold are:

1. A session has at most one active writer, and a worker that loses its lease must stop writing.
2. Quota admission and cooldown updates are atomic across processes.
3. Hard skill exclusions cannot fail open because of malformed or missing evidence.
4. Every byte marked summarized must be represented in the accepted summary.
5. Context sent to a provider respects the configured total budget.
6. Timeout/cancellation stops the entire subprocess tree.
7. Secrets are not persisted or logged merely because they do not match a known provider-token regex.
8. Published artifacts contain only intended files and a complete license.

Several of these invariants are currently violated or only partially enforced.

---

## 4. High-priority findings

### H-01 — Packaged CLI profiles disable permission controls by default

**Evidence**

- `src/onechat/profiles/claude.yaml:7` — `--permission-mode bypassPermissions`
- `src/onechat/profiles/agy.yaml:7` — `--dangerously-skip-permissions`
- `src/onechat/profiles/gemini.yaml:7` and `qwen.yaml:7` — `--approval-mode yolo`
- `src/onechat/profiles/workbuddy.yaml:6` — permissive mode
- `src/onechat/cli.py:240-241` — `chat` automatically selects CODE capability inside a Git repository

**Impact**

A normal documented workflow can give a model unrestricted command/file permissions. Prompt injection from repository content can become destructive file changes, credential access, or network exfiltration. The exact semantics vary by CLI, but the profiles explicitly request permissive modes.

**Recommendation**

Default to sandboxed, approval-required operation. Make unrestricted modes an explicit opt-in with a prominent trust-boundary warning. Keep Codex-style workspace sandboxing as the baseline where supported.

---

### H-02 — Git state capture can execute repository-controlled hooks with inherited credentials

**Evidence**

- `src/onechat/gitstate.py:16-30`
- `src/onechat/gitstate.py:47-75`

Both variants invoke `git status` in the target workdir while inheriting the process environment. Git honors repository configuration such as `core.fsmonitor` during status operations.

**Impact**

Pointing onechat at an untrusted extracted/downloaded repository can execute its configured fsmonitor command as the user. That command inherits API keys and other environment secrets. A temporary repository probe confirmed the hook executed; `git -c core.fsmonitor=false status` prevented it.

**Recommendation**

Invoke Git with `-c core.fsmonitor=false`, disable optional locks, and pass a minimal sanitized environment. Add a malicious-repository-config regression test.

---

### H-03 — Lease loss does not fence writes or deletion

**Evidence**

- `src/onechat/router.py:106-113` — renewal suppresses all failures and ignores a failed CAS.
- `src/onechat/store.py:132-151` — lease CAS exists, but summary writes do not verify ownership.
- `src/onechat/store.py:164-189` — turn/native writes do not verify a fencing token.
- `src/onechat/store.py:246-250` — deletion ignores active leases.

**Impact**

If renewal fails past the 300-second TTL, another process can acquire the session while the stale worker continues. The stale worker can still commit assistant turns, regress summary/native progress, collide on turn indexes, or modify the same workspace. Deleting a leased session can break an in-flight turn.

**Recommendation**

Use an owner/fencing generation on every session mutation, verify it in the same transaction, cancel the turn when ownership is lost, and reject/tombstone deletion of actively leased sessions.

---

### H-04 — Timeout/cancellation can leave subprocess descendants running

**Evidence**

- `src/onechat/executors/process.py:208-228`

`_terminate_group()` sends `SIGTERM`, waits only for the direct child, and sends `SIGKILL` only if the leader wait times out. If the leader exits but a descendant ignores `SIGTERM`, the surviving group never receives `SIGKILL`.

**Impact**

A timed-out coding agent can leave grandchildren running, continuing file modifications, commands, or network activity. This was reproduced with a TERM-ignoring descendant.

**Recommendation**

After the grace period, send `SIGKILL` to the process group whenever it still exists, regardless of leader status, then reap all processes. Test timeout and cancellation with a leader that exits and a descendant that ignores TERM.

---

### H-05 — Parser/pump failures do not stop the child and can be misreported as timeouts

**Evidence**

- `src/onechat/executors/process.py:144-149`
- `src/onechat/executors/process.py:80-85`
- `src/onechat/executors/cli.py:172-179`

`_drive()` checks pump exceptions only after all tasks, including `proc.wait()`, finish. A parser exception therefore does not cancel the child. If the watchdog expires first, the parser exception is lost. Generic exceptions also do not trigger process-group termination.

**Impact**

Malformed provider output can leave the agent executing until timeout, and the caller receives `TIMEOUT` instead of the actual parser `ERROR`.

**Recommendation**

Fail fast on the first pump/parser exception, cancel and drain sibling tasks, terminate the process group, and preserve the original exception for `CliExecutor`.

---

### H-06 — Codex warnings and recovered reconnects poison successful turns

**Evidence**

- `src/onechat/executors/parser_tool_streams.py:35-36,74-94`
- `tests/fixtures/cli/codex/new_turn.jsonl:2,4`

Every `item.completed` with `item.type == "error"` is treated as fatal, although Codex uses this shape for deprecation/context warnings. Top-level reconnect errors are also retained permanently. A later successful `turn.completed` does not clear them.

**Impact**

A successful Codex turn that emits a warning or recovers from a reconnect is classified as `ERROR`, triggering unnecessary failover/cooldown behavior.

**Recommendation**

Separate warnings/transient retries from terminal failures. Use `turn.failed` or unrecovered errors to determine failure. Add success-after-warning and success-after-reconnect tests.

---

### H-07 — Compaction can silently discard content while marking it summarized

**Evidence**

- `src/onechat/handoff.py:23-30,115-121,170-176`
- `src/onechat/store.py:147-151`

Eligibility uses full turn length, but summarizer input truncates each turn to `turn_max_chars`. `summary_upto` then advances over the entire original turn. A blank summary with nonzero `summary_upto` also causes history to be skipped.

**Impact**

A 511-character turn with `turn_max_chars=100` sent only 108 characters to the summarizer, yet the whole turn was marked summarized. A summarizer returning an empty string caused prior turns to disappear from future model context. This violates the core continuity promise.

**Recommendation**

Chunk and summarize all content, reject blank summaries, cap compaction input/output, and advance `summary_upto` only through content actually represented in the accepted summary.

---

### H-08 — Cooldown updates have cross-process lost-update and shortening races

**Evidence**

- `src/onechat/quota.py:266-286`
- `src/onechat/store.py:253-258`

Strike/delay calculation is a read-compute-write sequence followed by an unconditional upsert in separate transactions.

**Impact**

Concurrent failures can lose strike increments. A new timeout can shorten a much longer existing cooldown. Concurrent success can clear a freshly imposed cooldown. This can route traffic into auth/quota-blocked backends.

**Recommendation**

Increment strikes and decide cooldown atomically in SQLite. Prevent `until_ts` regression, define reason precedence, and make success-clearing conditional on request ordering/generation.

---

### H-09 — Hard skill gates have multiple fail-open paths

**Evidence**

- `src/onechat/contracts.py:44,53-79` — Pydantic ignores unknown fields; null/blank gates normalize to unrestricted.
- `src/onechat/selector.py:43-50` — unsupported `skills` values become `()`.
- `src/onechat/scoring.py:185-186` — structural tasks skip detection by default.

**Impact**

- `only_skill: [php]` is silently ignored, leaving a specialist unrestricted.
- `Need(skills={"js": True})` becomes empty and can bypass exclusions.
- `Audit Plugin.php` with `task_kind="audit"` detects no PHP skill, so `exclude_skills: [php]` fails open.

**Recommendation**

Forbid unknown executor/config fields, reject explicit null/blank hard gates, raise on unsupported skill input, accept `frozenset`, and decouple hard-gate evidence from scoring-only structural-task suppression.

---

### H-10 — Conversation storage is plaintext and created with permissive defaults

**Evidence**

- `src/onechat/sdk.py:95`
- `src/onechat/store.py:44-54,147-168`
- `src/onechat/redact.py:11-55`
- `README.md:44`

The database is opened without restrictive permissions. A probe confirmed mode `0644`. Redaction is heuristic and does not cover all secret forms; titles/run IDs are not sanitized.

**Impact**

On multiuser systems, other local users may read conversation history and workspace paths. AWS secret keys, query-string credentials, Basic auth, PEM blocks, and arbitrary non-provider-shaped secrets can survive. The README claim “Zero secrets stored” is too strong.

**Recommendation**

Create the directory as `0700` and DB/WAL/SHM files as `0600`. Expand redaction, sanitize metadata, and document plaintext storage plus best-effort redaction accurately.

---

### H-11 — Tool-event logging bypasses executor-specific secret redaction

**Evidence**

- `src/onechat/executors/cli.py:172-179`
- `src/onechat/cli.py:42-45`
- `src/onechat/executors/parser_formats.py:57-65`

Errors use the executor redactor, but live tool events are forwarded unchanged and written to stderr.

**Impact**

Commands containing configured environment secrets can leak into terminal or CI logs.

**Recommendation**

Apply the executor redactor to every event before invoking callbacks. Add a logging test with an arbitrary non-provider-shaped secret.

---

### H-12 — Fixture capture can persist credentials and sensitive output

**Evidence**

- `scripts/capture_cli.py:24-39,95-107`

The capture script recognizes only a small token subset and writes supplied environment values into metadata. Its own addendum requires a smoke test, but `tests/test_capture_cli.py` does not exist.

**Impact**

The documented capture workflow can commit plain secrets, fine-grained GitHub tokens, Bearer tokens, or sensitive provider output to fixtures.

**Recommendation**

Reuse `onechat.redact.make_redactor`, do not persist environment values, sanitize keys and timeout output, validate path components, and add adversarial sanitizer tests.

---

### H-13 — MIT license is incomplete and omitted from artifacts

**Evidence**

- `LICENSE:1-4` contains only the title and copyright line.
- `pyproject.toml:6` declares MIT.
- Built wheel/sdist contain no `LICENSE`.

**Impact**

Distributed packages do not carry the complete license notice. This is a release/compliance blocker.

**Recommendation**

Restore the full MIT text, declare `license-files = ["LICENSE"]`, and assert license presence in both artifact formats.

---

### H-14 — Publishing is not gated on CI, artifact validation, or version consistency

**Evidence**

- `.github/workflows/publish.yml:3-6,26-29`

Any published release or manual dispatch can build and publish without tests, `twine check`, clean-install smoke tests, or tag/version equality checks.

**Impact**

A mismatched tag or arbitrary branch can publish broken or incorrectly versioned artifacts. Protection depends entirely on external environment settings.

**Recommendation**

Require successful CI, verify tag equals package version, inspect both artifacts, install the wheel in a clean environment, and invoke `onechat --help` before publishing.

---

### H-15 — Default tests can access real home configuration and database

**Evidence**

- `tests/test_sdk.py:46-73`
- `tests/test_config.py:192,255`
- `src/onechat/sdk.py:93-101`

Several tests construct a real client or call `load_config()` without injecting `home` or `db_path`.

**Impact**

Ordinary test runs can load real env files, open/migrate the user's default database, mutate process environment, and leave connections open. Live tests can alter real cooldown state and incur provider cost.

**Recommendation**

Always inject `home=tmp_path` and a temporary `db_path`, close clients in fixtures, and require an explicit live-test environment variable with isolated state.

---

### H-16 — Existing session IDs silently ignore a different workdir

**Evidence**

- `src/onechat/sdk.py:128-137`
- `src/onechat/cli.py:82-89,103-105`

`session()` reuses an existing session without checking its stored workdir. The CLI reports the requested workdir rather than the effective one.

**Impact**

A CODE turn can execute in project A while the user is told it is operating in project B, potentially modifying the wrong repository.

**Recommendation**

Reject workdir mismatches unless an explicit migration option is supplied, and always report the stored effective workdir.

---

### H-17 — `onechat run` and builder roles can silently execute as CHAT

**Evidence**

- `src/onechat/sdk.py:30-55`
- `src/onechat/cli.py:63-100`
- `src/onechat/cli_doctor.py:210-212`

`Session.ask()` defaults to `capability="chat"`; `run` exposes `--role` but no capability override. `explain` assumes builder means CODE, so diagnostics and execution disagree.

**Impact**

The README coding example and `--role builder` can select a chat-only API backend, omit workspace state, and fail to perform the requested coding task.

**Recommendation**

Infer CODE for builder/code roles or expose `--capability`. Use one shared capability resolver for SDK, `run`, `chat`, and `explain`.

---

### H-18 — Handoff size limits are not actual total-size limits

**Evidence**

- `src/onechat/handoff.py:72-112,124-153`

`_brief_size()` omits fixed labels/workdir/overhead, `_bounded_recent()` always retains one turn, `delta_brief()` caps only the turn block, and `api_messages()` always retains one newest turn even when it exceeds the remaining budget.

**Impact**

Small configured budgets can be exceeded substantially. A 150-character budget produced an 864-character full brief. Oversized context increases cost and can trigger provider context-window failures.

**Recommendation**

Budget all serialized overhead, define whether the current prompt is excluded, enforce the final total, validate minimum budget sizes, and assert exact bounds in tests.

---

### H-19 — RPM/RPD enforcement is check-then-act, not admission control

**Evidence**

- `src/onechat/quota.py:95-108,149-159`
- `src/onechat/store.py:216-221`

Usage is recorded after execution. No in-flight reservation exists.

**Impact**

Two sessions/processes can both observe a free slot and exceed the provider limit. A probe with `rpm=1` dispatched two concurrent calls.

**Recommendation**

Atomically reserve a slot before dispatch and reconcile/release it after the attempt.

---

### H-20 — Environment loading contaminates subsequent clients/homes

**Evidence**

- `src/onechat/config.py:254-269,286-288`

`_load_env_file()` mutates process-global `os.environ` and only sets absent keys.

**Impact**

Loading home A and then home B in one process leaves B using A's values for identically named variables. Client B can send client A's API key to B's `base_url`.

**Recommendation**

Use client-scoped environment construction. At minimum, track loader-owned variables and allow a later home's file to replace those while preserving genuinely pre-existing variables.

---

## 5. Medium-priority findings

| ID | Area | Finding and evidence | Impact / minimal fix |
|---|---|---|---|
| M-01 | Concurrency | Session-lock cleanup checks only `locked()`, not waiters (`router.py:74-82`). | Queued waiters can be separated onto a new lock, causing spurious `SessionBusy` and broken FIFO behavior. Use waiter/refcount-aware cleanup. |
| M-02 | Cancellation | Assistant turn is committed before awaited compaction; `suppress(Exception)` does not catch `CancelledError` (`router.py:272-316`). | Cancellation can lose an already committed reply and cause duplicate retries. Return the committed reply or move compaction outside the commit boundary. |
| M-03 | Cooldowns | Shared propagation counts fallbacks without capability/tier/runtime filters, and explicit `retry_after_s` returns before propagation (`quota.py:242-255,267-272`). | Incompatible API executors can suppress propagation; same-profile siblings can continue hitting shared quota. Reuse routing eligibility and propagate explicit quota delays. |
| M-04 | Cooldowns | Module policy says ERROR never blacklists, but generic ERROR receives 60 seconds; sole-backend timeout suppresses backoff (`quota.py:3-4,187-220,273-279`). | Healthy backends are penalized for local errors while repeated sole-backend timeouts can retry without protection. Align policy and code. |
| M-05 | Prompt safety | Summaries become system messages; transcript text is interpolated without escaping the handoff delimiter (`handoff.py:23-26,67-69,135-152`). | Untrusted content can gain system-role priority or break the context boundary. Keep history as delimited untrusted data and escape delimiters. |
| M-06 | Data lifecycle | Turns/usage are never pruned; `delete_session()` leaves usage rows (`store.py:29-30,199-214,246-250`). | Disk/memory grow linearly; erased sessions retain identifiers. Add pagination/retention and delete or anonymize usage on erasure. |
| M-07 | Git capture | Output is fully buffered before `MAX_CHARS`; cancellation is not handled; sync variant omits staged diff (`gitstate.py:13-40,43-91`). | Large repositories can consume excess memory, cancellation can leak Git processes, and callers get inconsistent state. Stream with a cap and cancellation-safe cleanup. |
| M-08 | Migrations | WAL result is ignored; legacy `ALTER TABLE` is not serialized (`store.py:49-66`). | Unsupported filesystems may silently leave WAL; concurrent upgrades can fail. Verify WAL and serialize/re-check migrations. |
| M-09 | Retry parsing | Very large/nonfinite durations can overflow (`quota.py:59-66`; `api.py:49-55,222-230`). | Malformed provider output can crash handling or create effectively infinite cooldowns. Require finite bounded delays. |
| M-10 | CLI environment | Fresh turns inherit stale `ONECHAT_SESSION_ID` (`cli.py:145-149`). | Wrappers may resume the wrong conversation. Pop the variable before conditionally setting it. |
| M-11 | CLI classification | Failure classification ignores `ProcResult.stdout_lines` (`cli.py:153-164,217-236`). | Plain-text quota/auth output becomes generic ERROR. Include a bounded redacted stdout tail. |
| M-12 | Parser correctness | OpenCode tool-only success is rejected (`parser_tool_streams.py:171-172,204-217`). | Successful coding turns with no prose become ERROR. Mirror CC/Codex tool-only success handling. |
| M-13 | Parser correctness | Gemini-native `status: "error"` is ignored (`parser_cc.py:87-95`). | Partial text can be returned as DONE. Treat error/failure statuses and payloads as terminal. |
| M-14 | API streaming | Mid-stream exceptions lose partial text/usage (`api.py:161-179,238-245`). | SDK callers receive events but an empty final failure result. Preserve accumulation state across stream errors. |
| M-15 | API retry | Every HTTP 400 is retried without `stream_options` (`api.py:141-151`). | Invalid model/context errors cause duplicate requests or replaced errors. Retry only when the body identifies unsupported `stream_options`. |
| M-16 | API redaction | Redactor follows current env key, not the key used by an in-flight request (`api.py:82-84,106-108,212-219`). | Key A can survive in an error after rotation to key B. Redact current and previously used key snapshots. |
| M-17 | API lifecycle | Replaced API clients are not closed (`api.py:89-104,203-210`). | Repeated `asyncio.run()` or key rotation leaks sockets/clients. Close superseded clients deterministically. |
| M-18 | Parser tolerance | Nonfinite numbers and numeric Agy session IDs can crash parsing (`parser_formats.py:44-53`; `parser_tool_streams.py:112-114`). | Contradicts the tolerant-parser contract and can trigger delayed timeout. Reject nonfinite values and normalize IDs. |
| M-19 | Resource bounds | Total stdout/event history is unbounded; `_STDIN_SWITCH_CHARS` is unused (`process.py:73-74,168-190`; `cli.py:32`). | Verbose/malicious CLIs can exhaust memory; large handoffs can hit `E2BIG`. Bound aggregate output and implement stdin fallback. |
| M-20 | Benchmark routing | Promotion occurs before effective Need and calls `_usable(s)` without capability/tier/skills (`router.py:122-135`; `router_helpers.py:234-247`). | A specialist can replace a role target and break strict routing. Promote only targets eligible for the effective Need. |
| M-21 | Benchmark persistence | Each target override is written in a separate transaction (`benchmark.py:177-185`). | Overlapping runs can leave hybrid state. Persist a complete generation atomically. |
| M-22 | Benchmark probing | All targets use the Gemini `generateContent` endpoint (`benchmark.py:40-63,203-211`). | Groq/OpenAI-compatible targets can be marked healthy/down based on an unrelated proxy. Select probes by actual adapter. |
| M-23 | Doctor | Availability ignores quota/benchmark state; writable probe tests a sibling file; failures still exit 0 (`cli_doctor.py:17-24,66-97`). | Automation can see “healthy” while no executor is usable. Report effective usability, test a real SQLite write, and return nonzero on failure. |
| M-24 | CLI safety | Bare `onechat executors clear` clears all cooldowns (`cli.py:161-173`). | Accidental invocation removes auth/quota protection pool-wide. Require an ID or explicit `--all`. |
| M-25 | Accounting | Stale-native retry overwrites the first physical attempt before quota recording (`router.py:209-212`). | Failed-resume usage/cost is lost. Record both physical calls separately from cooldown classification. |
| M-26 | Retry hints | `eligible_specs()` ignores tier and strict role/model constraints (`router_helpers.py:42-55`). | `retry_at` can advertise a time when no executor can satisfy the request. Reuse structural selection filters. |
| M-27 | REPL | Invalid `/tier` is assigned before validation (`cli_repl.py:31-33,68-77`). | Subsequent turns remain poisoned. Validate before assignment or restore prior state. |
| M-28 | Diagnostics | `explain` defaults to no workdir (`cli.py:191-208`; `cli_doctor.py:156-165`). | Marker-only skill detection can differ from runtime. Default to resolved CWD and share effective-Need construction. |
| M-29 | Model selection | Non-skill branch ignores strict model matching (`selector.py:137-139,223-225`). | `--no-fallback --model` can run another model. Pass `strict=not allow_fallback`. |
| M-30 | Tier resolution | Benchmark clamp unconditionally returns HIGH (`selector.py:22-26`). | Explicit/escalated MAX is downgraded. Treat benchmark HIGH as a lower bound. |
| M-31 | Config validation | Inverted tier bounds are accepted (`config.py:77-78`). | Clamp can violate `max_tier`. Add `min_tier <= max_tier` validation. |
| M-32 | Skill aliases | Alias chains canonicalize inconsistently (`scoring.py:112-119,207-214`). | Explicit and detected skills can pass/fail the same gate differently. Normalize aliases to a fixed point and reject cycles. |
| M-33 | Skill detection | Workdir markers are scanned only when no prompt skill exists (`scoring.py:192-193,217-229`). | WordPress/mixed-language gates can reject valid work or fail open. Merge bounded marker evidence. |
| M-34 | Config parsing | Falsy non-mapping YAML becomes `{}` (`config.py:154-159,313-320`). | Malformed sections silently change policy. Convert only `None`; reject other non-mappings. |
| M-35 | Defaults | Programmatic and shipped defaults diverge (`config.py:46-140`; `defaults.yaml:18-39`). | Tests and production route differently. Use one source of truth and add parity tests. |
| M-36 | Scoring | Base-model scores overwrite exact-model scores (`scoring.py:144-149`). | Specific performance data is ignored. Apply fallback first, exact last. |
| M-37 | Numeric contracts | Negative/nonfinite costs, tokens, and scores are accepted (`contracts.py:52,66-67,100-103`; `scoring.py:91-94`). | Accounting and ordering become unsound. Require finite nonnegative values. |
| M-38 | Keyword matching | Tier keywords use substring matching; task/tier casing is inconsistent (`selector.py:63-79,291-303`). | Incidental text escalates cost; `Review`/`AUTO` behave incorrectly. Use boundaries and normalize inputs. |
| M-39 | Family avoidance | Selection treats `avoid_family` as preference, `_usable()` treats it as hard exclusion (`selector.py:264-268`; `router.py:247-258`). | Sole-usable/cooldown behavior contradicts selection. Choose one semantic everywhere. |
| M-40 | Transport security | Non-loopback `http://` API endpoints are accepted (`contracts.py:87-89`; `api.py:35-36`). | Credentials/content can travel in cleartext. Allow HTTP only for loopback unless explicitly opted in. |
| M-41 | CI compatibility | Only Python 3.12 is tested; CI uses `uv sync`, not `--locked` (`ci.yml:14-15,27-28`). | Advertised 3.13+/future dependency compatibility is unverified. Test advertised versions and use locked installs. |
| M-42 | Live compatibility | Captured `new_turn` fixtures are failures; Gemini lacks a happy-path fixture; live test skips per profile (`test_executor_contract.py:39-60,129-143`). | Synthetic tests do not prove current upstream success/resume formats. Add sanitized successful new/resume fixtures per backend. |
| M-43 | Documentation | README says out-of-box works, but defaults contain no executors; tier example omits `max_tier: 4` (`README.md:94,151-181`; `defaults.yaml:2-3,19-20`). | Fresh install cannot chat; documented MAX escalation is clamped. Provide a working minimal config and self-consistent example. |
| M-44 | Test quality | Some tests swallow assertions, skip missing cases, or use always-true OR assertions (`test_sdk.py:114-122`; `test_cli_executor.py:293-298`; `test_session_continuity_guarantees.py:164`). | Coverage is inflated without proving named behavior. Replace with precise assertions and required fixtures. |
| M-45 | Supply chain | Workflow actions use mutable tags; permissions are implicit (`ci.yml:18,20,24`; `publish.yml:19,21,23,29`). | Upstream tag movement can change executed code. Pin SHAs and declare least privilege. |
| M-46 | Compatibility docs | `docs/compat.md` is referenced but absent (`cli_doctor.py:18,24,101-105`; profile comments). | Compatibility provenance cannot be audited. Add the matrix or remove stale claims. |
| M-47 | Package hygiene | Wheel/sdist contain `onechat/.DS_Store`; `.gitignore` omits `.DS_Store` and `.env`. | Finder metadata enters releases; secret files are easier to commit accidentally. Add exclusions/ignore rules and artifact-content tests. |
| M-48 | Capture tooling | `profile`/`case` are used as path components without validation (`capture_cli.py:95-106`). | A caller can write outside the fixture root. Validate single safe path components. |
| M-49 | API semantics | `ExecutorSpec.reasoning_effort` is accepted for API specs but ignored (`contracts.py:55`; `api.py:129-139`). | Doctor/config imply behavior that does not exist. Document as CLI-only or reject/support it. |
| M-50 | CLI templates | Prompt separator logic knows only two-character value flags (`cli.py:89-100`). | Custom `--prompt {prompt}` templates break for prompts beginning with `-`. Make option arity profile-aware. |

---

## 6. Low-priority findings and hygiene items

- **L-01 — Sync Git capture omits staged diff stats** (`gitstate.py:24-30`), unlike the async path.
- **L-02 — Compaction input is not globally bounded** (`handoff.py:170-176`); per-turn truncation does not bound total summarizer cost.
- **L-03 — Benchmark HTTP response bodies are fully buffered** (`benchmark.py:62-63`); a compromised local endpoint can return unbounded data.
- **L-04 — Benchmark thread count equals target count** (`benchmark.py:171`); large user configs can create excessive threads.
- **L-05 — Session pinning accepts unvalidated tier integers** (`sdk.py:79-84`); later `Tier(...)` conversion can fail.
- **L-06 — `executors test` creates a persistent session** (`cli.py:142-150`), polluting history with diagnostic turns.
- **L-07 — CLI clients are generally not closed** (`cli.py`), which is usually harmless for short-lived commands but can leak resources in embedded/test use.
- **L-08 — Case/typing normalization remains inconsistent** across task kinds, tiers, and alias maps; consolidate validation at the boundary.
- **L-09 — `_load_env_file()` does not support inline comments or expansion** (`config.py:259-269`); malformed lines are silently ignored.
- **L-10 — Handoff configuration lacks positive/minimum constraints** (`config.py:39-43`), enabling nonsensical budgets and truncation values.

---

## 7. Assessment of the v0.3.0 routing changes

### What is correct

- `only_skills` and `exclude_skills` are present on `ExecutorSpec`.
- Exclusions take precedence over inclusions.
- Empty-skill `only_skills` matching fails closed when the gate is well-formed.
- The gate is applied in normal filtering, retry eligibility, and sole-usable calculations.
- Explicit executor pinning intentionally bypasses skill/tier/family/exclude filters while retaining basic availability/capability/cost checks.
- Effective detected skills are propagated through `Router` instead of being recomputed inconsistently.
- `max_keywords` escalation is non-exclusive with `high_keywords`.
- Codex/Claude/agy effort flags and OpenCode model variants are wired coherently for the primary new-turn path.
- Doctor output surfaces the new constraints.

### Remaining gaps

- Malformed gate declarations and invalid skill inputs can still fail open.
- Structural tasks can bypass exclusions because detection is skipped.
- Benchmark clamping can downgrade MAX to HIGH.
- The README example does not enable MAX because packaged `max_tier` remains 2.
- Strict model matching is not enforced without skills.
- Alias chains and workdir-marker merging remain inconsistent.
- Resume-argv effort precedence and API-spec effort semantics are not fully defined/tested.

---

## 8. Test strategy assessment

### Strengths

- 388 non-live tests pass with an isolated home.
- Source line coverage is 93%.
- Router, quota, parser, store, SDK, CLI, handoff, and continuity all have substantial tests.
- Parameterized SQL, WAL behavior, owner-checked lease release, large stdout lines, broken-pipe stdin, retry parsing, pricing, and incremental/batch parser equivalence are covered.
- The suite is fast: approximately 7 seconds locally.

### Highest-value missing tests

1. **Multi-process invariants:** lease expiry/fencing, cooldown lost updates, quota admission, deletion during active turns.
2. **Subprocess lifecycle:** TERM-ignoring descendants, parser exception with a long-lived child, cancellation cleanup.
3. **Compaction correctness:** exact byte representation, blank summaries, oversized single turns, delimiter injection.
4. **Hard-gate negative cases:** misspelled/null/blank gates, invalid skill collections, structural-task exclusions, mixed prompt/workdir evidence.
5. **Real provider compatibility:** successful new/resume fixtures for every packaged profile, including Gemini and OpenCode tool-only turns.
6. **API failure semantics:** unrelated 400, NaN/Inf retry headers, partial-stream failure, key rotation during requests, client closure.
7. **Privacy:** DB/WAL permissions, arbitrary secrets in tool events/metadata/Git output, capture-script sanitization.
8. **Packaging/release:** complete license, artifact allowlist, tag/version equality, clean wheel install and CLI smoke test.
9. **Hermeticity:** all tests isolated from real home/config/database/provider state.
10. **Configuration parity:** shipped YAML defaults versus programmatic defaults.

---

## 9. Security and privacy summary

### Confirmed strengths

- No shell invocation in executor argument construction.
- SQL values are parameterized; no SQL injection was found.
- `yaml.safe_load` is used.
- Workdirs are resolved and validated before subprocess creation.
- Async API calls have end-to-end timeouts and disable SDK retries.
- Known provider-token shapes and configured env values are redacted from persisted turn text and errors.
- PyPI publishing uses Trusted Publishing/OIDC rather than a stored token.

### Material risks

- Packaged agents can run with approval controls disabled.
- Git repository configuration can execute commands with inherited secrets.
- Tool events can leak arbitrary configured secrets to logs.
- SQLite files are readable by other local users under common umasks.
- Redaction is heuristic and does not cover all credential forms or metadata.
- Fixture capture can persist secrets.
- Non-loopback cleartext API endpoints are accepted.

---

## 10. Release and packaging summary

### Positive

- Version `0.3.0` is consistent across `pyproject.toml`, `uv.lock`, and built artifacts.
- Wheel contains the CLI entry point, defaults, and profile YAML files.
- `uv build` succeeds.
- Lockfile validation passes and includes hashes.
- Trusted Publishing is configured.

### Blocking issues

- MIT license text is incomplete and absent from artifacts.
- `.DS_Store` is included in wheel and sdist.
- Publish workflow does not require CI, artifact inspection, clean install, or tag/version consistency.
- Python 3.13+ compatibility is advertised but not tested.
- Real CLI resume/happy-path compatibility is not proven by current fixtures.

---

## 11. Prioritized remediation plan

### P0 — Before the next release

1. Make CLI profiles sandboxed/approval-required by default.
2. Disable Git fsmonitor and sanitize the Git subprocess environment.
3. Add lease fencing, owner-checked writes, and safe deletion.
4. Fix process-tree termination and parser fail-fast behavior.
5. Prevent compaction from marking unseen/blank content summarized.
6. Make cooldown updates atomic and prevent cooldown shortening.
7. Close all hard-gate fail-open paths.
8. Restrict DB/WAL permissions and strengthen redaction, including tool events.
9. Fix fixture-capture secret handling.
10. Restore/package the complete MIT license and exclude `.DS_Store`.
11. Gate publishing on CI, tag/version equality, artifact checks, and clean-install smoke tests.
12. Make the test suite hermetic.

### P1 — Core correctness and reliability

1. Implement atomic quota admission or clearly document best-effort limits.
2. Enforce exact total handoff budgets.
3. Fix Codex warning/reconnect classification, OpenCode tool-only success, and Gemini error results.
4. Fix API retry/stream/redaction/client-lifecycle edge cases.
5. Resolve capability inference and workdir mismatch behavior.
6. Make benchmark promotion need-aware and probing adapter-aware.
7. Align cooldown/error/avoid-family semantics across selection and accounting.
8. Preserve partial API output and stale-retry usage.

### P2 — Configuration, diagnostics, and maintainability

1. Add strict config validation: unknown fields, finite/nonnegative numbers, tier bounds, mapping-only YAML.
2. Unify defaults, alias normalization, skill evidence, and capability resolution.
3. Fix strict model matching, retry hints, REPL recovery, and `explain` workdir parity.
4. Add retention/pagination and complete ephemeral/deletion cleanup.
5. Expand CI to advertised Python versions and locked dependency installs.
6. Add successful real-CLI fixtures and a tracked compatibility matrix.
7. Pin Actions to commit SHAs and declare explicit permissions.
8. Correct README first-run/tier examples and document plaintext storage/redaction limits.

---

## 12. Final verdict

onechat is a promising and well-tested tool with a clean separation between routing policy, persistence, and executor adapters. The v0.3.0 feature work is mostly coherent, and the existing suite provides a strong regression base.

However, the current release has material security, continuity, accounting, and compliance defects. The highest-risk problems are not stylistic: they can execute repository-controlled commands, leave coding agents running, lose conversation content, corrupt cooldown state, leak credentials, or publish incomplete artifacts.

**Recommendation:** hold the next release until all P0 items are fixed and covered by regression tests. After that, the P1/P2 work can be sequenced without destabilizing the core architecture.
