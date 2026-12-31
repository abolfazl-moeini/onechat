# onechat

[![CI](https://github.com/abolfazl-moeini/onechat/actions/workflows/ci.yml/badge.svg)](https://github.com/abolfazl-moeini/onechat/actions/workflows/ci.yml)
[![PyPI version](https://img.shields.io/pypi/v/onechat-cli.svg)](https://pypi.org/project/onechat-cli/)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](https://github.com/abolfazl-moeini/onechat/blob/main/LICENSE)

**The Problem:** You are deep into a coding or debugging session with Claude Code, Codex, or Gemini CLI—then you hit a rate limit, quota wall, or timeout. Switching tools means starting a fresh terminal and re-explaining your entire context from scratch.

**The Solution:** `onechat` gives you **one persistent chat session that survives AI backend switches**. It automatically detects quota/auth/timeout failures, places the failing backend on cooldown, generates a compact handoff brief (plus current git state), and continues the exact same conversation on the next available CLI agent or OpenAI-compatible API.

> **TL;DR — Connect Custom MCP to Gemini (`Gemini.app` / Gemini CLI):**
> Want Gemini to call your local `onechat` pool (Claude Code, Codex, OpenCode, APIs) directly as a local `stdio` MCP? Jump to [**Connect Custom MCP to Gemini (TL;DR)**](#connect-custom-mcp-to-gemini-tldr).

---

## Supported Backends

| Backend | Kind | Profile / Parser | Notes |
|---|---|---|---|
| **Claude Code** (`claude`) | CLI | `claude` | Native JSONL stream + session resume |
| **OpenAI Codex** (`codex`) | CLI | `codex` | Native JSONL stream + session resume |
| **Google Gemini CLI** (`gemini`) | CLI | `gemini` | Stream JSON + session resume |
| **OpenCode** (`opencode`) | CLI | `opencode` | Multi-provider CLI + model routing |
| **Qwen Code** (`qwen`) | CLI | `qwen` | Stream JSON + session resume |
| **OpenAI-compatible APIs** | API | `kind: api` | Groq, OpenRouter, DeepSeek, Cerebras, local vLLM/Ollama |
| **Gemini Desktop** | `gemini_desktop` | macOS AX / Windows UIA | Task Mode and connected folders. Windows runtime verification pending. |
| **Additional CLI profiles** | CLI | `agy`, `autoclaw`, `workbuddy`, `qoder`, `zcode` | Built-in YAML profiles + custom `~/.onechat/profiles/*.yaml` |

---

## How It Works

```mermaid
flowchart LR
    U["User / SDK / CLI (`onechat chat` or `onechat run`)"] --> R["Router"]
    R --> S["Selector (Tier, Capabilities, Skills, Cost)"]
    S --> Q["Quota & Cooldown Book (SQLite WAL)"]
    Q -->|Available| E1["Primary Executor (CLI / API)"]
    E1 -->|Quota / Timeout / Error| H["Handoff Brief + Git State"]
    H --> E2["Fallback Executor (Next Backend)"]
    E1 -->|Done| DB[("~/.onechat/onechat.db")]
    E2 -->|Done| DB
```

- **Same backend next turn?** Uses native session resume (`--resume`) for zero extra token overhead.
- **Switched to a different backend?** Injects a bounded `<asf-handoff>` summary + recent turns + current git status/diff so the new model picks up seamlessly.
- **No secrets in config:** API keys are read from environment variables (`os.environ` or `~/.onechat/env`) and redacted from logs, errors, and SQLite on a best-effort basis. Conversation history is stored in plaintext SQLite (directory `0700`, files `0600`); do not paste secrets into prompts.

---

## Installation

Package on PyPI: https://pypi.org/project/onechat-cli/  
Source on GitHub: https://github.com/abolfazl-moeini/onechat

```bash
# Install globally as a CLI tool (recommended)
uv tool install onechat-cli

# Or with pip
pip install onechat-cli

# Or run one-off without installing
uvx --from onechat-cli onechat doctor
```

---

## Quick Start

```bash
# 1. Check installed CLI binaries, API key env vars, and SQLite DB
onechat doctor

# 2. Start an interactive multi-backend chat REPL
onechat chat

# 3. Run a single turn in a persistent session
onechat run "Find why tests/test_auth.py is flaky" --session my-debug --capability code

# 4. Inspect executor pool, cooldowns, and session history
onechat executors list
onechat sessions list
onechat sessions export my-debug --format md
```

Inside `onechat chat`:
- `/use <executor>` — switch backend mid-conversation without losing context
- `/tier low|medium|high` — override reasoning/cost tier
- `/status` — inspect active session, executor, and cooldowns
- `/exit` — quit

---

## Configuration (`~/.onechat/config.yaml`)

`onechat` ships with built-in CLI profiles and safe defaults. Add at least one executor to your config to start chatting; it deep-merges `~/.onechat/config.yaml` (or `$ONECHAT_CONFIG`).

```yaml
db_path: ~/.onechat/onechat.db

# Required: define your prioritized executor pool (free -> subscription -> paid)
executors:
  - id: codex-main
    kind: cli
    profile: codex
    model: gpt-5-codex
    family: openai
    tier: 3
    cost: subscription
    capabilities: [chat, code]

  - id: claude-main
    kind: cli
    profile: claude
    model: claude-sonnet-4-5
    family: anthropic
    tier: 3
    cost: subscription
    capabilities: [chat, code]

  - id: gemini-cli
    kind: cli
    profile: gemini
    model: gemini-2.5-pro
    family: google
    tier: 2
    cost: free
    capabilities: [chat, code]

  - id: groq-fast
    kind: api
    base_url: https://api.groq.com/openai/v1
    model: llama-3.3-70b-versatile
    api_key_env: GROQ_API_KEY
    family: meta
    tier: 2
    cost: free
    capabilities: [chat]

  - id: openrouter-fallback
    kind: api
    base_url: https://openrouter.ai/api/v1
    model: qwen/qwen3-coder:free
    api_key_env: OPENROUTER_API_KEY
    family: qwen
    tier: 3
    cost: free
    capabilities: [chat]

  # Hard skill gate: never pick this model for an unrelated prompt.
  - id: wp-specialist
    kind: cli
    profile: opencode
    model: openrouter/nvidia/nemotron-3.5-super-vl-120b-a12b
    family: nvidia
    tier: 2
    cost: free
    capabilities: [chat]
    only_skills: [php, wordpress, sql]
    reasoning_effort: xhigh

tier_policy:
  cost_order: [free, subscription, paid]
  allow_paid: false
  max_tier: 4
  max_keywords: [lock-free, distributed consensus, compiler]

cooldown:
  quota_cooldown_s: 7200
  timeout_cooldown_s: 7200
  error_cooldown_s: 14400
  auth_cooldown_s: 86400
  share_profile_cooldown: true

handoff:
  recent_turns: 6
  turn_max_chars: 4000
  brief_max_chars: 24000
  compact_threshold_chars: 30000

roles:
  builder: codex
  reviewer: claude
  auditor: codex
```

### Hard skill gates, tier escalation, and effort

- `only_skills` / `exclude_skills` are **hard gates** on an executor: unless the prompt
  explicitly pins it, an executor with `only_skills` is never selected when none of the
  detected skills match (fail-closed). `exclude_skills` wins over `only_skills`.
- `tier_policy.max_keywords` escalates matching prompts to `Tier.MAX`. Keep
  `tier_policy.max_tier: 4` if you want that escalation to survive the final clamp.
- `reasoning_effort: low|medium|high|xhigh|max` overrides the per-turn default for Codex
  and Claude/agy, and appends `#<effort>` to OpenCode models that do not already carry a
  variant.
- Packaged CLI profiles are approval-required by default. Permissive/YOLO flags are
  opt-in: set `ONECHAT_ALLOW_UNSAFE=1` to enable them.
- CLI children receive a minimal environment by default. Set `inherit_env: true` on an
  executor only when a backend genuinely needs the full parent environment.
- Use `--capability code` (or a `builder`/`code` role) for coding turns; the SDK default
  remains `capability="chat"`.

---

## Python SDK

```python
from onechat import OneChatClient

client = OneChatClient()
session = client.session(workdir=".")

# Turn 1: runs on the best available executor
reply1 = session.ask_sync("Summarize the architecture of src/")
print(f"[{reply1.executor_id}] {reply1.text}")

# Turn 2: force a switch or let failover handle quota automatically
reply2 = session.ask_sync(
    "Now write unit tests for the config loader",
    executor="claude-main",
    capability="code",
)
print(f"[{reply2.executor_id}] {reply2.text}")
```

---

## Connect Custom MCP to Gemini (TL;DR)

Expose `onechat` to **`Gemini.app`** (macOS / Windows) or **Gemini CLI** as a zero-dependency local `stdio` MCP server — **no Docker, no tunnel, no OAuth, no open port**.

### 1. Get the absolute `onechat` path (important for GUI apps)

GUI apps like `Gemini.app` start with a minimal `PATH` and often cannot find `~/.local/bin/onechat`. Resolve the full path once:

```bash
# macOS / Linux
which onechat          # e.g. /Users/you/.local/bin/onechat

# Windows (PowerShell)
(Get-Command onechat).Source   # e.g. C:\Users\you\.local\bin\onechat.exe
```

### 2. Import JSON into `Gemini.app`

Open **`Gemini.app` → Settings → Connected Apps → Custom Apps → Add custom app → Local MCP → Import JSON Config**, and paste (replacing paths with yours):

```json
{
  "mcpServers": {
    "onechat": {
      "command": "/Users/you/.local/bin/onechat",
      "args": [
        "mcp",
        "--allow-root", "/Users/you/Dev",
        "--default-workdir", "/Users/you/Dev",
        "--timeout", "300"
      ],
      "env": {
        "ONECHAT_ALLOW_UNSAFE": "1"
      }
    }
  }
}
```

- **`--allow-root` (repeatable):** Restricts every tool `workdir` to those directory trees (fail-closed). Always set this.
- **`--default-workdir`:** Fallback directory when a tool call omits `workdir` (must be inside `--allow-root` if set).
- **`--config` (optional):** Custom path to `config.yaml` (defaults to `~/.onechat/config.yaml`).
- **`ONECHAT_ALLOW_UNSAFE: "1"` (optional):** Packaged CLI profiles require interactive approval by default; omit this `env` block for read-only/chat use, or include it explicitly for unattended file edits via `capability="code"`.
- **No global install?** Set `"command": "/path/to/uvx"` and `"args": ["--from", "onechat-cli", "onechat", "mcp", "--allow-root", "/Users/you/Dev"]`.

### 3. Connect to Gemini CLI (optional)

Add the exact same `"mcpServers"` entry to `~/.gemini/settings.json`, or register via CLI:

```bash
gemini mcp add onechat -- "$(which onechat)" mcp --allow-root "$HOME/Dev" --default-workdir "$HOME/Dev"
```

### 4. Verify in 5 seconds (local stdio smoke test)

```bash
printf '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"smoke","version":"1.0"}}}\n{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n' \
  | onechat mcp --allow-root "$PWD" --default-workdir "$PWD"
```

Expected output: JSON-RPC responses with `serverInfo.name = "onechat"` and the 5 tools below.

### 5. AI Agent Cheat Sheet (MCP Tool Reference)

| Tool | Purpose | Key Parameters |
|---|---|---|
| `onechat_ask` | Run one turn with persistent session & automatic failover | `prompt` *(required)*, `workdir`, `session_id` / `new_session`, `capability` (`auto`\|`chat`\|`code`), `tier`, `executor`, `role`, `model`, `skills`, `allow_fallback`, `timeout_s` |
| `onechat_sessions_list` | List recent sessions | `limit` (1–100), `workdir` |
| `onechat_session_show` | Inspect a session's summary & recent turns | `session_id` *(required)*, `limit` (1–100) |
| `onechat_executors_list` | Show configured executors, cooldowns, and usage | *(none)* |
| `onechat_explain` | Dry-run routing decision without calling a model | `prompt` *(required)*, `workdir`, `role`, `tier`, `capability`, `skills` |

**Rules for AI agents calling `onechat` MCP:**
1. Always pass `workdir` inside `--allow-root` (or rely on `--default-workdir`).
2. Omit `session_id` to continue the latest session for that `workdir`; pass `session_id` to target a specific session, or `new_session: true` to start fresh (never set both).
3. Pass `capability: "code"` (or `role: "builder"`) when requesting file edits; use `onechat_explain` first to verify routing if unsure.
4. Set `allow_fallback: false` together with `executor` or `model` when strict backend pinning is required.

---

## Gemini Desktop Backend (macOS & Windows)

Drive the native **Gemini Desktop** app's Task Mode directly from `onechat` (no API key, no cookies, no clipboard clobbering, no private macOS frameworks). It compiles a tiny zero-dependency native helper on first use into a dedicated OS-private cache directory (`~/Library/Caches/onechat/gemini-desktop/bin/` on macOS via `swiftc`, or `%LOCALAPPDATA%\onechat\gemini-desktop-cache\bin\` on Windows via built-in `.NET Framework 4.8 csc.exe`):

```yaml
executors:
  - id: gemini-desktop
    kind: gemini_desktop
    model: neon
    family: google
    tier: 3
    cost: subscription
    capabilities: [chat, code]
```

**Requirements:**
- **macOS 15+:** `/Applications/Gemini.app` signed in with Task Mode + Connected Folders configured once in Settings, main window open with the sidebar visible, and Accessibility permission granted to your terminal/host app.
- **Windows 11 (24H2+):** `%LOCALAPPDATA%\Google\Gemini\Gemini.exe` signed in with Task Mode + Connected Folders configured, main window un-minimized with the sidebar expanded.
- Native Swift/C# helper sources under `src/onechat/executors/gemini_desktop/` are adapted from MIT-licensed `judygirlsuper/GeminiAgent` (license preserved at `LICENSE.GeminiAgent`), extended with bilingual `dismiss-backup-prompt` handling and pre-followup idle synchronization.
- Windows live verification checklist & handoff guide: [docs/gemini-desktop-windows-handoff.md](docs/gemini-desktop-windows-handoff.md).

Use a trusted connected folder. The app reads the plaintext task from `.onechat-gemini-ipc/<turn_id>/prompt.md` under that folder and writes `result.md` there. Onechat removes those files on normal completion, errors and cancellation. A crash or filesystem error can leave files behind. A completion marker detects incomplete responses but cannot authenticate a writer with access to the folder.

Desktop turns sharing a state directory run one at a time. Keep `desktop_state_dir` private, absolute and outside connected folders; compiled helper binaries stay in the separate OS-private cache directory. Fresh slot creation runs one lightweight initialization turn before submitting the first user prompt. Gemini uses the model selected in its UI (so strict model pins with `allow_fallback=False` exclude `gemini_desktop`, while explicit executor pins still work). Onechat reports the observed model when available. The helper can continue past a verified backup-limit card without a backup. Tool approvals remain manual.

## Web App Backend (Chrome Extension)

`web_app` executors send chat requests through a local Chrome extension to Grok, ChatGPT,
Perplexity, or DeepSeek. The extension uses Chrome Native Messaging and a private bridge.
It automates the ordinary chat UI and does not bypass sign-in, CAPTCHA, or human
verification. Check each provider's terms before using this backend.

Export the unpacked extension with `onechat web extension-path`, load the directory at
`chrome://extensions` with Developer mode enabled, install the host using the
extension's 32-character ID, then reload the extension once and verify with `status`:

```bash
onechat web install-host --browser chrome --extension-id <extension-id>
onechat web status
```

Supported browser names are `chrome`, `brave`, `edge`, `arc`, and `chromium`. Private host
state defaults to `~/.onechat/web-bridge` on macOS/Linux and `%LOCALAPPDATA%\onechat\web-bridge`
on Windows. `ONECHAT_WEB_BRIDGE_STATE` may select another absolute path. Keep the state
directory outside the session `workdir` (avoid running with `workdir=$HOME` unless
`ONECHAT_WEB_BRIDGE_STATE` / `web_state_dir` points elsewhere).

Example executor entries:

```yaml
executors:
  - id: grok-web
    kind: web_app
    profile: grok_web
    model: grok-web
    tier: 2
    capabilities: [chat]
    cost: free
    family: xai
  - id: chatgpt-search
    kind: web_app
    profile: chatgpt_web
    model: chatgpt-web
    tier: 3
    capabilities: [chat]
    cost: free
    family: openai
    web_mode: search
  - id: perplexity-pro
    kind: web_app
    profile: perplexity_web
    model: perplexity-web
    tier: 2
    capabilities: [chat]
    cost: subscription
    family: perplexity
    web_mode: pro
  - id: deepseek-web
    kind: web_app
    profile: deepseek_web
    model: deepseek-web
    tier: 1
    capabilities: [chat]
    cost: free
    family: deepseek
```

These executors are chat-only and do not receive local workspace instructions, Git state,
workspace handoff context, coding transcripts, or unverified session summaries. MCP users
can route through configured web executors with `onechat_ask`; Chrome and the bridge must
run on the MCP host machine. See [docs/web-app-extension.md](docs/web-app-extension.md)
for platform setup and selector calibration.
