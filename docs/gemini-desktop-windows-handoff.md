# Windows Handoff & Verification Guide — `gemini_desktop` Executor

This document is for the developer (or Antigravity agent) continuing the **`onechat`** `gemini_desktop` backend on **Windows**.

---

## 1. Current Status

The original macOS implementation passed a live two-turn test with Gemini.app v1.159.5.1849 and Neon. The hardened Swift helper has a separate offline self-test. Recheck live selectors after updating the app.

The Windows sources syntax- and type-check on macOS with Roslyn (`csc.dll -langversion:5`) using a local `JavaScriptSerializer` stub. Real `.NET Framework 4.8 csc.exe` compilation (including `System.Web.Extensions.dll`), Job Object lifecycle, NTFS handle semantics, and live UI Automation still require verification on Windows (keep Windows support marked experimental until verified). Use local NTFS project folders. Avoid UNC paths, junctions, home-directory roots, and duplicate connected folder names.

### Files Involved

| Path | Role |
| --- | --- |
| `src/onechat/executors/gemini_desktop/native_win/Models.cs` | Exit codes, JSON output, and Windows metadata paths |
| `src/onechat/executors/gemini_desktop/native_win/UISelectors.cs` | UIA selectors & bilingual copy table (targeted at Electron `app-1.29.3`) |
| `src/onechat/executors/gemini_desktop/native_win/AccountAndFolders.cs` | `account_config` & `connected_folders.json` parsing + reparse-point checks |
| `src/onechat/executors/gemini_desktop/native_win/UiaCore.cs` | COM UIA wrappers (`FindFirst`, `FindAll`, `InvokeElement`, Win32 foreground restore) |
| `src/onechat/executors/gemini_desktop/native_win/WindowAndSidebar.cs` | Main window, `RootWebArea`, sidebar, modals, rename |
| `src/onechat/executors/gemini_desktop/native_win/Submission.cs` | Pure-UIA `ValuePattern` write + readback + single-shot Send (no clipboard, no `SendInput`) |
| `src/onechat/executors/gemini_desktop/native_win/PolicyAndConfirm.cs` | Folder chip check & strict Allow-once confirmation |
| `src/onechat/executors/gemini_desktop/native_win/Program.cs` | CLI entry point (`self-test`, `check`, `resolve-mount`, `dismiss-modal`, `dismiss-backup-prompt`, `conv-status`, `send`, `stop`, `prepare-slot`, `rename-slot`) |
| `src/onechat/executors/gemini_desktop/win_compat.py` | Windows `msvcrt` lock, NTFS reparse-point (`0x0400`) check, hidden subprocess flags, `is_pid_alive`, `%LOCALAPPDATA%` state dir |
| `src/onechat/executors/gemini_desktop/helper.py` | Auto-compiles `native_win/*.cs` with built-in `.NET Framework 4.8 csc.exe` into `%LOCALAPPDATA%\onechat\gemini-desktop-cache\bin\onechat-gemini-uia-<digest>.exe` |
| `src/onechat/executors/gemini_desktop/ipc.py` | Hardened `<mount>/.onechat-gemini-ipc/<turn_id>/` handoff (`prompt.md` + `result.md` + `DONE:<turn_id>`) |
| `src/onechat/executors/gemini_desktop/executor.py` | `GeminiDesktopExecutor` (`dismiss-backup-prompt` once per attention episode, `_wait_until_idle` before follow-up, redaction, timeout/cancel stop) |
| `tests/test_gemini_desktop_executor.py` | Unit tests (macOS + Windows mocks) |

---

## 2. Quick-Start Prompt for Antigravity on Windows

Open the `onechat` repo in Antigravity on Windows and paste:

> Follow `docs/gemini-desktop-windows-handoff.md` step by step. First verify prerequisites and compile `native_win/*.cs` using `.NET Framework 4.8 csc.exe` (via `ensure_helper_built`). Fix any compile errors or UIA selector mismatches against the installed `Gemini.exe`, run `self-test`, `check`, `resolve-mount`, the full `pytest` suite, and the live 2-turn `OneChatClient` E2E test (including file edit + `native_resume`). Report exact results for every step and keep all prompts and error messages in English.

---

## 3. Prerequisites on Windows

1. **OS:** Windows 11 (24H2+ recommended).
2. **Gemini Desktop:** Official app installed and signed in at:
   - `%LOCALAPPDATA%\Google\Gemini\Gemini.exe`
   - Keep the **main window open (not minimized; behind other windows is fine)** with the **left sidebar expanded**.
   - Make sure **Task Mode** works on your account and at least one parent folder (e.g., `C:\Users\<you>\Projects`) is added in Gemini **Settings → Tasks → Connected Folders**.
3. **Metadata files expected by `Models.cs` (read-only):**
   - `%LOCALAPPDATA%\Google\Gemini\Config\account_config`
   - `%LOCALAPPDATA%\Gemini\connected_folders.json`
   - `%LOCALAPPDATA%\Google\Gemini\logs\gemini.log` (optional wake signal)
   > If your Gemini version stores any of these at a different path, record the real paths and update `native_win/Models.cs`.
4. **Build toolchain:** Built-in `.NET Framework 4.8` compiler (no Visual Studio required):
   - `%SystemRoot%\Microsoft.NET\Framework64\v4.0.30319\csc.exe` (or `Framework\v4.0.30319\csc.exe`).
5. **Python & `uv`:** Python 3.12+ (x64) and `uv`.
6. **Elevation parity (UIPI):** Run PowerShell/Antigravity at the **same integrity level** (both non-admin) as `Gemini.exe`, otherwise UIA access fails with UIPI mismatch.

---

## 4. Step-by-Step Verification (PowerShell)

Run all commands from the root of the `onechat` repo.

### Step 1 — Sync environment & run unit tests

```powershell
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run pytest -q
```

Verify `tests/test_gemini_desktop_executor.py` passes on real Windows (`msvcrt`, `is_reparse_point_path`, `hidden_subprocess_kwargs`).

### Step 2 — Compile `onechat-gemini-uia-<digest>.exe` & run `self-test`

This compiles `native_win/*.cs` with `csc.exe` via `onechat`'s real builder into `%LOCALAPPDATA%\onechat\gemini-desktop-cache\bin\onechat-gemini-uia-<digest>.exe`:

```powershell
$BIN = uv run python -c "from onechat.executors.gemini_desktop.helper import ensure_helper_built; from onechat.executors.gemini_desktop.win_compat import default_helper_cache_dir; print(ensure_helper_built(default_helper_cache_dir()))"
if ($LASTEXITCODE -ne 0) { throw "Helper build failed" }
& $BIN self-test
if ($LASTEXITCODE -ne 0) { throw "Helper self-test failed" }
```

Expect exit code 0 and `{"ok":true,"code":0,...}`.
If `csc.exe` reports any syntax/type error (especially in the newly added `dismiss-backup-prompt` block in `native_win/Program.cs`), fix it and re-run Step 2.

### Step 3 — Verify `check`, `resolve-mount`, and `dismiss-backup-prompt`

Replace `<CONNECTED_PARENT>` with a folder you authorized in Gemini Desktop (e.g., `C:\Users\alice\Projects`):

```powershell
& $BIN check
& $BIN resolve-mount --dir "<CONNECTED_PARENT>"
& $BIN dismiss-backup-prompt
```

**Expected:**
- `check`: `"ok": true`, `"gemini_running": true`, `"account_state": "resolved"` or `"single_account_verified"`, non-empty `"connected_folders"`.
- `resolve-mount`: `"ok": true`, `"mount_dir"` points to `<CONNECTED_PARENT>`.
- `dismiss-backup-prompt`: `"ok": true`, `"backup_skipped": false` (the untargeted probe never clicks).

### Step 4 — Verify `onechat doctor`

Add a temporary config (or update `%USERPROFILE%\.onechat\config.yaml`):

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

Then run:

```powershell
uv run onechat doctor
```

**Expected:** `gemini-desktop: kind=gemini_desktop ... available=True usable=True ... app=yes compiler=yes`. (Note: `onechat doctor` reports static installation/compiler availability, not live `Gemini.exe` window or sign-in readiness — Step 3 `check` verifies live UI readiness.)

### Step 5 — Live 2-turn `OneChatClient` E2E test (read + `native_resume` + cleanup)

Replace `<CONNECTED_PARENT>` below with your authorized folder. The test creates a unique scratch directory and closes SQLite before cleanup. Only the scratch directory and temporary configuration are removed.

```powershell
@'
import asyncio, pathlib, shutil, tempfile, yaml
from onechat.sdk import OneChatClient

parent = pathlib.Path(r"<CONNECTED_PARENT>")
wd = pathlib.Path(tempfile.mkdtemp(prefix="onechat-gd-live-", dir=parent))
(wd / "token.txt").write_text("ONECHAT_WIN_DESKTOP_OK_2026\n", encoding="utf-8")

tmp_home = pathlib.Path(tempfile.mkdtemp(prefix="onechat-gd-win-"))
cfg_path = tmp_home / "config.yaml"
cfg_path.write_text(yaml.safe_dump({
    "db_path": str(tmp_home / "onechat.db"),
    "executors": [{
        "id": "gemini-desktop",
        "kind": "gemini_desktop",
        "model": "neon",
        "tier": 3,
        "capabilities": ["chat", "code"],
        "cost": "subscription",
        "family": "google",
    }],
}), encoding="utf-8")

client = OneChatClient(config_path=cfg_path, home=tmp_home)

async def main():
    sess = client.session(workdir=wd)

    print("TURN 1 starting...", flush=True)
    r1 = await sess.ask(
        "Read-only task: read token.txt in the target project directory and reply with only the exact token inside it.",
        executor="gemini-desktop",
        capability="code",
        allow_fallback=False,
        timeout_s=240,
        on_event=lambda e: print(f"  [ev] {e.kind}: {e.text}", flush=True),
    )
    print(f"TURN 1: stop={r1.stop} mode={r1.continuity_mode} native={r1.native_session_id} model={r1.served_model!r} text={r1.text!r}")
    assert r1.stop == "done", r1
    assert "ONECHAT_WIN_DESKTOP_OK_2026" in r1.text, r1.text

    print("TURN 2 starting (native_resume)...", flush=True)
    r2 = await sess.ask(
        "Without re-reading token.txt, repeat the exact token from your previous turn and append _T2.",
        executor="gemini-desktop",
        capability="code",
        allow_fallback=False,
        timeout_s=240,
        on_event=lambda e: print(f"  [ev] {e.kind}: {e.text}", flush=True),
    )
    print(f"TURN 2: stop={r2.stop} mode={r2.continuity_mode} native={r2.native_session_id} model={r2.served_model!r} text={r2.text!r}")
    assert r2.stop == "done", r2
    assert r2.continuity_mode == "native_resume", r2.continuity_mode
    assert r1.native_session_id and r2.native_session_id == r1.native_session_id
    assert "ONECHAT_WIN_DESKTOP_OK_2026_T2" in r2.text
    print("LIVE_WINDOWS_GEMINI_DESKTOP_E2E_OK")

try:
    asyncio.run(main())
finally:
    client.close()
    shutil.rmtree(wd)
    shutil.rmtree(tmp_home)
'@ | uv run python -
```

### Step 6 — Optional real file-edit & timeout/cancel checks

1. **File edit test:** In a scratch folder inside `<CONNECTED_PARENT>`, ask `gemini-desktop` to fix a small buggy `calc.py` and verify the edited file on disk with `python`.
2. **Backup-limit prompt test:** If `<CONNECTED_PARENT>` exceeds 100,000 files, verify the executor only clicks **Continue** on a matching backup card in the selected conversation. Tool approval must remain manual.
3. **Timeout/cancel test:** Start a slow turn with `timeout_s=15` (or cancel the asyncio task) and verify `stop` fires, `Gemini.exe` stops generating, and `.onechat-gemini-ipc` is cleaned up.
4. **Reparse-point / NTFS junction test:** Create a directory junction (`mklink /J`) as `.onechat-gemini-ipc` in a temp folder and confirm `create_turn_ipc` refuses it with `ValueError`.
5. **Wheel check:**
   ```powershell
   uv build
   ```

---

## 5. Known Risks / Likely Fixes on Windows

| Symptom | Where to check | Likely cause / fix |
| --- | --- | --- |
| `csc.exe` compile error in `Program.cs` | `native_win/Program.cs` (`dismiss-backup-prompt` block) | Check exact `UiaCore` helper signatures and `using` imports |
| `check` says `connected_folders.json` missing | `native_win/Models.cs` & `AccountAndFolders.cs` | Newer `Gemini.exe` may have moved the file or changed JSON schema |
| `prepare-slot` fails to attach folder or rename | `native_win/WindowAndSidebar.cs` & `UISelectors.cs` | UIA tree labels changed vs Electron `app-1.29.3`; inspect with **Accessibility Insights for Windows** and update `UISelectors.cs` |
| `send` fails with `readback_mismatch` | `native_win/Submission.cs` | Quill editor blank/focus behavior changed; adjust `TextPattern.DocumentRange.Select()` settle wait |
| Turn hangs on `"waiting for manual confirmation"` | `native_win/Program.cs` (`dismiss-backup-prompt`) | Windows wording/structure of the backup-limit card differs; dump element `Name` + parent chain and update `backupMarkers` |
| `UIPI elevation mismatch` | Shell / Antigravity launch mode | Run both `Gemini.exe` and Antigravity/PowerShell non-elevated |
| `pytest` lock or temp-dir failure | `src/onechat/executors/gemini_desktop/win_compat.py` | Verify the lock file has a first byte and check `os.lstat().st_file_attributes` |
| `terminate_proc_group` leaves child alive | `src/onechat/executors/gemini_desktop/helper.py` | Check the isolated Python supervisor and kill-on-close job in `win_compat.py` |

---

## 6. Rules to Keep While Fixing

- **English only** for prompts sent to Gemini and JSON `error`/`message` outputs (bilingual Chinese labels are allowed **only** inside `UISelectors.*` and `dismiss-backup-prompt` matchers).
- **No clipboard writes (`SetClipboardData`), no global `SendInput`, no CDP / `app.asar` patching, no reading cookies/tokens.**
- Run `uv run ruff format --check .`, `uv run ruff check .`, `uv run pytest -q`, and `uv build` after any fix.
- Do **not** commit or alter unrelated files.

---

## 7. Report Back Checklist

When finished on Windows, share:

- [ ] Windows version & `Gemini.exe` version
- [ ] `csc.exe` compile + `self-test` output
- [ ] `check` & `resolve-mount` output (sanitize any personal paths if sharing publicly)
- [ ] `uv run pytest -q` result
- [ ] Live 2-turn `OneChatClient` result (`Turn 1`, `Turn 2 native_resume`, `served_model`)
- [ ] Any file-edit, backup-card, or junction-rejection test results
- [ ] Exact diff/fixes needed in `native_win/` or `win_compat.py` (if any)
