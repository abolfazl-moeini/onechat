from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from onechat.config import CooldownPolicy, HandoffConfig, RouterConfig, TierPolicy, load_config
from onechat.contracts import (
    Capability,
    CostClass,
    ExecutorSpec,
    Stop,
    Tier,
    TurnRequest,
    TurnResult,
)
from onechat.executors.web_app.bridge import site_lock
from onechat.executors.web_app.executor import WebAppExecutor
from onechat.executors.web_app.installer import (
    export_extension_dir,
    install_native_host,
    resolve_onechat_command,
    uninstall_native_host,
)
from onechat.handoff import delta_brief, handoff_brief
from onechat.quota import QuotaBook
from onechat.router_helpers import advance_native, build_request, make_summarizer
from onechat.selector import Need, order_candidates
from onechat.store import Store


def _abs_tmp(name: str) -> str:
    import tempfile

    return str(Path(tempfile.gettempdir()) / name)


def web_spec(eid: str = "grok-web", **overrides) -> ExecutorSpec:
    data = {
        "id": eid,
        "kind": "web_app",
        "profile": "grok_web",
        "model": "grok-web-free",
        "tier": Tier.LOW,
        "capabilities": frozenset({Capability.CHAT}),
        "cost": CostClass.FREE,
        "family": "xai",
        "web_state_dir": _abs_tmp("onechat-web"),
    }
    data.update(overrides)
    return ExecutorSpec(**data)


def test_web_app_spec_validation() -> None:
    allowed = {
        "grok_web": ("default", "deepsearch", "think"),
        "chatgpt_web": ("default", "search", "deep_research"),
        "perplexity_web": ("default", "pro"),
        "deepseek_web": ("default", "search", "deepthink", "deepthink_search"),
    }
    for profile, modes in allowed.items():
        for mode in modes:
            web_spec(profile=profile, web_mode=mode)
    for profile in (None, "unknown_web"):
        with pytest.raises(ValidationError):
            web_spec(profile=profile)
    for capabilities in (
        frozenset({Capability.CODE}),
        frozenset({Capability.CHAT, Capability.CODE}),
    ):
        with pytest.raises(ValidationError):
            web_spec(capabilities=capabilities)
    with pytest.raises(ValidationError):
        web_spec(web_mode="research")
    for field, value in (
        ("base_url", "https://example.com"),
        ("api_key_env", "TOKEN"),
        ("reasoning_effort", "high"),
        ("desktop_state_dir", _abs_tmp("state")),
    ):
        with pytest.raises(ValidationError):
            web_spec(**{field: value})
    for kind, extra in (
        ("cli", {"profile": "codex", "capabilities": {"chat"}}),
        ("api", {"base_url": "https://x", "api_key_env": "X", "capabilities": {"chat"}}),
        ("gemini_desktop", {"profile": None, "capabilities": {"chat"}}),
    ):
        data = {
            "id": "other",
            "kind": kind,
            "profile": "codex",
            "model": "m",
            "tier": Tier.LOW,
            "capabilities": {"chat", "code"},
            "cost": CostClass.FREE,
            "family": "f",
            **extra,
            "web_mode": "chat",
        }
        with pytest.raises(ValidationError):
            ExecutorSpec(**data)
        data.pop("web_mode")
        data["web_state_dir"] = _abs_tmp("state")
        with pytest.raises(ValidationError):
            ExecutorSpec(**data)
    with pytest.raises(ValidationError):
        web_spec(web_state_dir="relative/dir")


def test_web_app_config_expands_tilde_using_home(tmp_path: Path) -> None:
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "executors:\n"
        "  - id: grok-web\n"
        "    kind: web_app\n"
        "    profile: grok_web\n"
        "    model: grok-web-free\n"
        "    tier: 1\n"
        "    capabilities: [chat]\n"
        "    cost: free\n"
        "    family: xai\n"
        "    web_state_dir: ~/.onechat/wb\n",
        encoding="utf-8",
    )
    config = load_config(user_path=cfg, home=tmp_path)
    assert config.executors[0].web_state_dir == str(tmp_path / ".onechat" / "wb")


def test_web_app_excluded_from_strict_model_pins() -> None:
    spec = web_spec()

    def usable(_spec: ExecutorSpec) -> bool:
        return True

    policy = TierPolicy(allow_paid=True)
    assert not order_candidates(
        Need(model="grok-web-free", allow_fallback=False), Tier.LOW, [spec], usable, policy
    )
    assert not order_candidates(
        Need(executor_id="grok-web", model="grok-web-free", allow_fallback=False),
        Tier.LOW,
        [spec],
        usable,
        policy,
    )
    assert [
        item.id
        for item in order_candidates(
            Need(executor_id="grok-web", allow_fallback=False), Tier.LOW, [spec], usable, policy
        )
    ] == ["grok-web"]


def test_web_app_privacy_no_bootstrap_no_workspace_handoff_no_summarizer(tmp_path: Path) -> None:
    (tmp_path / "AGENTS.md").write_text("PRIVATE workspace instruction", encoding="utf-8")
    spec = web_spec(web_state_dir=str(tmp_path / "state"))
    cfg = RouterConfig(
        db_path=Path(":memory:"),
        executors=[],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
    )
    session = {"id": "s", "workdir": str(tmp_path), "summary": "", "summary_upto": -1}
    fresh = build_request(session, spec, Need(), "Review this tweet", [], "", False, cfg, None)
    assert "<workspace-context>" not in fresh.prompt and str(tmp_path) not in fresh.prompt
    handoff = build_request(
        session,
        spec,
        Need(),
        "Review this tweet",
        [{"idx": 0, "role": "user", "text": "hi"}],
        "SECRET GIT",
        False,
        cfg,
        None,
    )
    assert "Working directory:" not in handoff.prompt
    assert "Workspace state:" not in handoff.prompt and str(tmp_path) not in handoff.prompt
    store = Store(":memory:")
    quota = QuotaBook(store)
    runner = type("Runner", (), {"spec": spec})()
    summarize = make_summarizer(cfg, {spec.id: runner}, quota, lambda _s: True, tmp_path)
    with pytest.raises(RuntimeError, match="no summarizer available"):
        import asyncio

        asyncio.run(summarize("private"))
    warnings = advance_native(store, "s", spec, TurnResult(stop=Stop.DONE), 0, False)
    assert warnings and "no native_session_id" in warnings[0]
    assert "Working directory:" not in handoff_brief(
        session, [], "SECRET", False, cfg.handoff, include_workspace=False
    )
    assert "Workspace state:" not in delta_brief([], "SECRET", cfg.handoff, include_workspace=False)


def test_web_app_quota_structural_and_sole_usable(tmp_path: Path) -> None:
    cfg = RouterConfig(
        db_path=tmp_path / "q.db",
        executors=[],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
        cooldown=CooldownPolicy(auth_cooldown_s=111, error_cooldown_s=222),
    )
    store = Store(":memory:")
    quota = QuotaBook(store, clock=lambda: 1000, policy=cfg.cooldown)
    spec = web_spec()
    quota.record(spec, TurnResult(stop=Stop.AUTH), "", None, False, [spec], {})
    assert store.get_cooldown(spec.id)["until_ts"] == 1111
    structural = TurnResult(stop=Stop.ERROR, error_kind="structural_local")
    other = web_spec("other-web")
    quota.record(spec, structural, "", None, False, [spec, other], {})
    assert store.get_cooldown(spec.id)["until_ts"] >= 1222
    quota.record(other, structural, "", None, True, [other], {})
    assert store.get_cooldown(other.id) is None


def test_installer_validates_extension_id_and_browser(tmp_path: Path):
    with pytest.raises(ValueError):
        install_native_host("not-an-id", "chrome", home=tmp_path, state_dir=tmp_path / "state")
    with pytest.raises(ValueError):
        install_native_host("a" * 32, "unknown", home=tmp_path, state_dir=tmp_path / "state")


def test_installer_macos_writes_manifest_and_wrapper(tmp_path: Path, monkeypatch):
    import json
    import stat

    monkeypatch.setattr("onechat.executors.web_app.installer.sys.platform", "darwin")
    state = tmp_path / "private state"
    manifest = install_native_host(
        "a" * 32, "chrome", home=tmp_path, state_dir=state, onechat_bin=["/usr/local/bin/onechat"]
    )
    data = json.loads(manifest.read_text())
    wrapper = Path(data["path"])
    assert data["name"] == "com.onechat.web_bridge" and data["type"] == "stdio"
    assert data["allowed_origins"] == ["chrome-extension://" + "a" * 32 + "/"]
    assert stat.S_IMODE(wrapper.stat().st_mode) == 0o700
    assert "/usr/local/bin/onechat web host --state-dir" in wrapper.read_text()
    uninstall_native_host("chrome", home=tmp_path, state_dir=state)
    assert not manifest.exists()


def test_installer_windows_writes_manifest_cmd_wrapper_and_registry(tmp_path: Path):
    import json

    writes = []
    manifest = install_native_host(
        "a" * 32,
        "chrome",
        home=tmp_path,
        state_dir=tmp_path / "state dir",
        onechat_bin=[r"C:\Users\A%B Test\onechat.exe"],
        is_windows=True,
        registry_writer=lambda key, path: writes.append((key, path)),
    )
    payload = json.loads(manifest.read_text())
    wrapper = Path(payload["path"]).read_bytes().decode()
    assert wrapper.startswith("@echo off\r\nchcp 65001 >nul\r\n") and "A%%B Test" in wrapper
    assert "--state-dir" in wrapper and "%*" in wrapper
    assert writes[0][0] == r"SOFTWARE\Google\Chrome\NativeMessagingHosts\com.onechat.web_bridge"


def test_resolve_onechat_command_falls_back_to_module_cli(monkeypatch):
    import sys

    monkeypatch.setattr("onechat.executors.web_app.installer.shutil.which", lambda _name: None)
    assert resolve_onechat_command() == [sys.executable, "-m", "onechat.cli"]


def test_export_extension_dir_copies_fixture_tree(tmp_path: Path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "manifest.json").write_text("{}")
    (source / ".DS_Store").write_text("ignored")
    dest = export_extension_dir(tmp_path / "export", source=source)
    assert (dest / "manifest.json").exists() and not (dest / ".DS_Store").exists()


def test_web_host_cli_accepts_chrome_extra_origin_args(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from onechat.cli import app

    async def fake_host(_state_dir):
        return None

    monkeypatch.setattr("onechat.executors.web_app.cli.run_native_host", fake_host)
    result = CliRunner().invoke(
        app,
        [
            "web",
            "host",
            "--state-dir",
            str(tmp_path),
            "chrome-extension://" + "a" * 32 + "/",
            "--parent-window=0",
        ],
    )
    assert result.exit_code == 0, result.output


def test_executor_factory_builds_web_app_executor():
    from onechat.executors import build_executor

    assert isinstance(build_executor(web_spec(), {}), WebAppExecutor)


def test_executor_happy_path_fresh_and_native_resume(tmp_path: Path):
    from types import SimpleNamespace

    class Client:
        def __init__(self):
            self.messages = []

        async def run_turn(self, msg, on_progress=None, timeout_s=None):
            self.messages.append(msg)
            if on_progress:
                on_progress({"message": "working"})
            return SimpleNamespace(
                status="ok",
                text="Answer",
                conversation_id="c/abc123",
                observed_model="Grok 3",
                error=None,
                retry_after_s=None,
            )

    client = Client()
    spec = web_spec(web_state_dir=str(tmp_path / "state"))
    executor = WebAppExecutor(spec, client_factory=lambda _p: client)
    executor.available = lambda: True
    events = []
    req = TurnRequest(prompt="hello", workdir=tmp_path / "work")
    result = __import__("asyncio").run(executor.run(req, events.append))
    assert result.stop == Stop.DONE and result.native_session_id == "c/abc123"
    assert result.served_model == "Grok 3" and events[0].kind == "status"
    req2 = req.model_copy(update={"native_session_id": "c/abc123"})
    __import__("asyncio").run(executor.run(req2))
    assert client.messages[0].mode == "default" and client.messages[1].conversation_id == "c/abc123"


def test_executor_boundary_guards(tmp_path: Path):
    spec = web_spec(web_state_dir=str(tmp_path / "state"))

    class Client:
        called = False

        async def run_turn(self, *args, **kwargs):
            self.called = True
            raise OSError("broken")

    client = Client()
    executor = WebAppExecutor(spec, client_factory=lambda _p: client)
    executor.available = lambda: True
    asyncio = __import__("asyncio")
    workdir = tmp_path / "work"
    blank = asyncio.run(executor.run(TurnRequest(prompt=" ", workdir=workdir)))
    assert blank.stop == Stop.ERROR and not client.called
    large = asyncio.run(executor.run(TurnRequest(prompt="x" * 64001, workdir=workdir)))
    assert large.error_kind == "context_overflow" and not client.called
    broken = asyncio.run(executor.run(TurnRequest(prompt="hello", workdir=workdir)))
    assert broken.error_kind == "structural_local" and broken.duration_s >= 0
    overlap = WebAppExecutor(web_spec(web_state_dir=str(workdir / "state")))
    overlap.available = lambda: True
    denied = asyncio.run(overlap.run(TurnRequest(prompt="hello", workdir=workdir)))
    assert denied.error_kind == "structural_local"


def test_executor_maps_auth_quota_stale_and_empty_result(tmp_path: Path):
    from types import SimpleNamespace

    from onechat.router_helpers import stale_session

    class Client:
        status = "auth_required"
        error = "Please sign in to Chrome"
        text = ""

        async def run_turn(self, *args, **kwargs):
            return SimpleNamespace(
                status=self.status,
                text=self.text,
                conversation_id=None,
                observed_model=None,
                error=self.error,
                retry_after_s=None,
            )

    client = Client()
    executor = WebAppExecutor(
        web_spec(web_state_dir=str(tmp_path / "state")), client_factory=lambda _p: client
    )
    executor.available = lambda: True

    def ask():
        return __import__("asyncio").run(
            executor.run(TurnRequest(prompt="hello", workdir=tmp_path / "work"))
        )

    assert ask().stop == Stop.AUTH
    client.status, client.error = "quota_exceeded", "Limit reached, try again in 2 hours"
    quota = ask()
    assert quota.stop == Stop.QUOTA and quota.error_kind == "session_quota"
    assert quota.retry_after_s == 7200
    client.status, client.error = "stale_conversation", "thread missing"
    stale = ask()
    assert stale.stop == Stop.ERROR and stale_session(stale.error)
    client.status, client.error, client.text = "ok", None, "  "
    assert ask().error == "Empty response from web app"


def test_executor_timeout_sends_cancel_turn(tmp_path: Path):
    class Client:
        cancelled = False

        async def run_turn(self, *args, **kwargs):
            raise TimeoutError("timeout")

        async def cancel_turn(self, _target, _site):
            self.cancelled = True

    client = Client()
    executor = WebAppExecutor(
        web_spec(web_state_dir=str(tmp_path / "state")), client_factory=lambda _p: client
    )
    executor.available = lambda: True
    result = __import__("asyncio").run(
        executor.run(TurnRequest(prompt="hello", workdir=tmp_path / "work"))
    )
    assert result.stop == Stop.TIMEOUT and result.error_kind == "timeout_wall"
    assert client.cancelled


def test_executor_cancellation_sends_shielded_cancel_and_releases_lock(tmp_path: Path):
    import asyncio

    class Client:
        cancelled = False

        async def run_turn(self, *args, **kwargs):
            await asyncio.Event().wait()

        async def cancel_turn(self, _target, _site):
            await asyncio.sleep(0)
            self.cancelled = True

    client = Client()
    executor = WebAppExecutor(
        web_spec(web_state_dir=str(tmp_path / "state")), client_factory=lambda _p: client
    )
    executor.available = lambda: True

    async def exercise():
        task = asyncio.create_task(
            executor.run(TurnRequest(prompt="hello", workdir=tmp_path / "work"))
        )
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert client.cancelled
    with site_lock(tmp_path / "state", "grok_web", non_blocking=True):
        pass


def test_doctor_reports_web_app_executor_status(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    from onechat.cli_doctor import _print_executors

    spec = web_spec(web_state_dir=str(tmp_path / "state"))
    executor = SimpleNamespace(spec=spec, available=lambda: False)
    client = SimpleNamespace(
        config=SimpleNamespace(executors=[spec], roles={}, benchmark=None),
        executors={spec.id: executor},
        store=SimpleNamespace(get_executor_overrides=lambda: {}, get_cooldown=lambda _id: None),
        router=SimpleNamespace(_usable=lambda _spec: False),
    )
    monkeypatch.setattr("onechat.executors.web_app.installer.installed_hosts", lambda: ["chrome"])
    monkeypatch.setattr("onechat.executors.web_app.bridge.is_bridge_alive", lambda _p: False)
    output = []
    _print_executors(client, output.append)
    line = next(value for value in output if "kind=web_app" in value)
    assert "site=grok_web" in line and "host=yes" in line and "bridge=down" in line


def test_extension_manifest_least_privilege_boundaries():
    import json

    manifest_path = (
        Path(__file__).parents[1] / "src/onechat/executors/web_app/extension/manifest.json"
    )
    manifest = json.loads(manifest_path.read_text())
    assert manifest["manifest_version"] == 3
    assert set(manifest["permissions"]) == {
        "nativeMessaging",
        "tabs",
        "scripting",
        "alarms",
        "storage",
    }
    assert not set(manifest["permissions"]) & {
        "cookies",
        "debugger",
        "webRequest",
        "clipboardRead",
        "clipboardWrite",
        "<all_urls>",
    }
    assert set(manifest["host_permissions"]) == {
        "https://grok.com/*",
        "https://chatgpt.com/*",
        "https://www.perplexity.ai/*",
        "https://chat.deepseek.com/*",
    }


def test_extension_js_has_no_forbidden_apis_and_valid_syntax():
    import shutil
    import subprocess

    extension = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    files = list(extension.rglob("*.js"))
    assert files
    for path in files:
        source = path.read_text()
        for forbidden in (
            "document.cookie",
            "navigator.clipboard",
            'execCommand("copy")',
            "eval(",
            "new Function",
            'world: "MAIN"',
        ):
            assert forbidden not in source
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(path)], check=True)


def test_all_four_site_adapters_present_valid_and_registered():
    import re
    import shutil
    import subprocess

    from onechat.contracts import WEB_APP_PROFILE_MODES

    extension = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    adapter_dir = extension / "content/adapters"
    names = {
        "grok_web": "grok",
        "chatgpt_web": "chatgpt",
        "perplexity_web": "perplexity",
        "deepseek_web": "deepseek",
    }
    required = (
        "startUrl",
        "conversationUrlRegex",
        "extractConversationId",
        "buildConversationUrl",
        "composerSelectors",
        "sendButtonSelectors",
        "stopButtonSelectors",
        "assistantMessageSelectors",
        "selectMode",
        "authPatterns",
        "quotaPatterns",
        "extractResponse",
    )
    for profile in WEB_APP_PROFILE_MODES:
        path = adapter_dir / f"{names[profile]}.js"
        source = path.read_text()
        assert f'OneChatSiteAdapters["{profile}"]' in source
        for field in required:
            assert re.search(rf"\b{field}\s*:", source) or re.search(rf"\b{field}\s*\(", source)
        if shutil.which("node"):
            subprocess.run(["node", "--check", str(path)], check=True)
    perplexity = (adapter_dir / "perplexity.js").read_text().lower()
    assert (
        "sign in to continue" in perplexity
        and "sign in to continue" not in perplexity.split("quotapatterns", 1)[1]
    )


def test_export_bundled_extension_dir_copies_all_files(tmp_path: Path):
    dest = export_extension_dir(tmp_path / "ext")
    assert (dest / "manifest.json").is_file()
    assert (dest / "background.js").is_file()
    assert (dest / "content/common.js").is_file()
    for name in ("grok", "chatgpt", "perplexity", "deepseek"):
        assert (dest / "content/adapters" / f"{name}.js").is_file()


def test_executor_client_timeout_has_grace_window(tmp_path: Path):
    from types import SimpleNamespace

    seen = {}

    class Client:
        async def run_turn(self, msg, on_progress=None, timeout_s=None):
            seen["msg"] = msg.timeout_s
            seen["client"] = timeout_s
            return SimpleNamespace(
                status="ok",
                text="ok",
                conversation_id=None,
                observed_model=None,
                error=None,
                retry_after_s=None,
            )

    executor = WebAppExecutor(
        web_spec(web_state_dir=str(tmp_path / "state")), client_factory=lambda _p: Client()
    )
    executor.available = lambda: True
    __import__("asyncio").run(
        executor.run(TurnRequest(prompt="hi", workdir=tmp_path / "work", timeout_s=1800))
    )
    assert seen["msg"] == 1800 and seen["client"] == 1805


def test_installer_windows_isolates_per_browser_manifests(tmp_path: Path):
    state = tmp_path / "win-state"
    chrome_manifest = install_native_host(
        "a" * 32,
        "chrome",
        home=tmp_path,
        state_dir=state,
        onechat_bin=[r"C:\onechat.exe"],
        is_windows=True,
        registry_writer=lambda _k, _v: None,
    )
    edge_manifest = install_native_host(
        "a" * 32,
        "edge",
        home=tmp_path,
        state_dir=state,
        onechat_bin=[r"C:\onechat.exe"],
        is_windows=True,
        registry_writer=lambda _k, _v: None,
    )
    assert chrome_manifest != edge_manifest
    uninstall_native_host(
        "edge",
        home=tmp_path,
        state_dir=state,
        is_windows=True,
        registry_deleter=lambda _k: None,
    )
    assert chrome_manifest.exists() and not edge_manifest.exists()


def test_web_status_cli_accepts_state_dir_and_pings_live_bridge(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from onechat.cli import app

    checked = []
    monkeypatch.setattr(
        "onechat.executors.web_app.cli.is_bridge_alive",
        lambda path: checked.append(Path(path)) or False,
    )
    monkeypatch.setattr("onechat.executors.web_app.cli.installed_hosts", lambda: [])
    res = CliRunner().invoke(app, ["web", "status", "--state-dir", str(tmp_path / "custom")])
    assert res.exit_code == 0 and checked == [tmp_path / "custom"]

    class FakeClient:
        def __init__(self, _state):
            pass

        async def ping(self, timeout_s=3):
            return {"type": "pong", "ok": True, "extension_version": "0.1.0", "sites": ["grok_web"]}

    monkeypatch.setattr("onechat.executors.web_app.cli.is_bridge_alive", lambda _p: True)
    monkeypatch.setattr("onechat.executors.web_app.cli.BridgeClient", FakeClient)
    live = CliRunner().invoke(app, ["web", "status", "--state-dir", str(tmp_path / "custom")])
    assert live.exit_code == 0 and "extension: connected (v0.1.0, sites=grok_web)" in live.output


def test_executor_redacts_spec_env_in_text_progress_and_diagnose(tmp_path: Path, monkeypatch):
    from types import SimpleNamespace

    secret = "super-secret-value-9999"

    class Client:
        async def ping(self):
            return {"ok": True, "note": f"user@example.com {secret}"}

        async def site_status(self, site):
            return {"ok": True, "site": site, "path": "/Users/alice/dev"}

        async def run_turn(self, msg, on_progress=None, timeout_s=None):
            if on_progress:
                on_progress({"message": f"working for user@example.com {secret} /Users/alice/dev"})
            return SimpleNamespace(
                status="ok",
                text=f"reply with {secret}",
                conversation_id=None,
                observed_model=None,
                error=None,
                retry_after_s=None,
            )

    spec = web_spec(web_state_dir=str(tmp_path / "state"), env={"MY_SECRET": secret})
    executor = WebAppExecutor(spec, client_factory=lambda _p: Client())
    executor.available = lambda: True
    monkeypatch.setattr("onechat.executors.web_app.installer.installed_hosts", lambda: ["chrome"])
    events = []
    res = __import__("asyncio").run(
        executor.run(TurnRequest(prompt="hi", workdir=tmp_path / "work"), events.append)
    )
    assert secret not in res.text
    assert secret not in events[0].text and "user@example.com" not in events[0].text
    assert "alice" not in events[0].text
    diag = __import__("asyncio").run(executor.diagnose())
    assert (
        secret not in str(diag) and "user@example.com" not in str(diag) and "alice" not in str(diag)
    )


def test_executor_holds_site_lock_during_cancel_and_propagates_cancel(tmp_path: Path):
    import asyncio

    state = tmp_path / "state"
    lock_held_during_cancel = []

    class Client:
        async def run_turn(self, *args, **kwargs):
            raise TimeoutError("timed out")

        async def cancel_turn(self, _target, _site):
            try:
                with site_lock(state, "grok_web", non_blocking=True):
                    lock_held_during_cancel.append(False)
            except BlockingIOError:
                lock_held_during_cancel.append(True)
            await asyncio.sleep(0.2)

    executor = WebAppExecutor(
        web_spec(web_state_dir=str(state)), client_factory=lambda _p: Client()
    )
    executor.available = lambda: True

    async def exercise():
        task = asyncio.create_task(
            executor.run(TurnRequest(prompt="hi", workdir=tmp_path / "work"))
        )
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert lock_held_during_cancel == [True]


def test_default_extension_dir_is_outside_bridge_state_and_rejects_symlink(tmp_path: Path):
    from onechat.executors.web_app.bridge import default_web_state_dir
    from onechat.executors.web_app.installer import default_extension_dir

    ext_dir = default_extension_dir(home=tmp_path)
    bridge_dir = default_web_state_dir(home=tmp_path)
    assert ext_dir != bridge_dir and not ext_dir.is_relative_to(bridge_dir)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)
    with pytest.raises(ValueError, match="linked"):
        export_extension_dir(link)


def test_extension_js_behavioral_invariants_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const chatgptCode = fs.readFileSync({str(ext / "content/adapters/chatgpt.js")!r}, "utf8");

let listeners = 0;
const makeEl = (text, attrs = {{}}) => ({{
  innerText: text, offsetWidth: 10, offsetHeight: 10,
  getClientRects: () => [{{}}],
  getAttribute(k) {{ return attrs[k] ?? null; }},
  contains(other) {{ return other === this; }},
  clicked: 0,
  click() {{ this.clicked++; }},
}});
const composer = makeEl("");
const assistantMsg = makeEl("Please sign in to see rate limit details");
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: assistantMsg.innerText }},
    querySelector: (sel) => sel.includes("prompt") ? composer : null,
    querySelectorAll: (sel) =>
      sel.includes("prompt") ? [composer] : sel.includes("assistant") ? [assistantMsg] : [],
  }},
  chrome: {{
    runtime: {{
      id: "ext-id-1",
      onConnect: {{ addListener: () => {{ listeners++; }} }},
    }},
  }},
  TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
vm.runInNewContext(commonCode, ctx);
assert.strictEqual(listeners, 1, "onConnect listener must be registered only once");

// truncateFrameText enforces both 256k char cap and 890k byte cap
const big = "a".repeat(300000);
const frameFn = (t) => ({{ id: "x".repeat(32), text: t }});
const capped = ctx.window.OneChatWebCommon.truncateFrameText(frameFn, big);
assert.strictEqual(capped.truncated, true);
assert.ok(capped.text.length <= 256000);

const emojis = "😀".repeat(250000);
const ecap = ctx.window.OneChatWebCommon.truncateFrameText(frameFn, emojis);
assert.strictEqual(ecap.truncated, true);
const encBytes = new TextEncoder().encode(JSON.stringify(frameFn(ecap.text))).length;
assert.ok(encBytes <= 890000);

// No false AUTH / QUOTA from assistant text when composer is visible
const common = ctx.window.OneChatWebCommon;
assert.strictEqual(
  common.detectAuthOrChallenge([], [/sign in/i], ['textarea[data-testid*="prompt"]']),
  null,
);
assert.strictEqual(
  common.detectQuotaBanner([/rate limit/i], ['[data-message-author-role="assistant"]']),
  null,
);

// waitForEnabledSendButton waits for a disabled button to enable before returning
const sendBtn = makeEl("Send");
sendBtn.disabled = true;
setTimeout(() => {{ sendBtn.disabled = false; }}, 40);
const activeSearch = makeEl("Search", {{ "aria-pressed": "true" }});
ctx.document.querySelector = (sel) =>
  sel.includes("send-button") ? sendBtn : sel.includes("Search") ? activeSearch : composer;
ctx.document.querySelectorAll = (sel) =>
  sel.includes("send-button") ? [sendBtn] : sel.includes("Search") ? [activeSearch] : [composer];
common.waitForEnabledSendButton(['button[data-testid="send-button"]'], 500).then((btn) => {{
  assert.strictEqual(btn, sendBtn, "must wait for enabled send button");
  console.log("SEND_WAIT_OK");
}});

// contenteditable setComposerText does not fire duplicate InputEvent when execCommand succeeds
let inputDispatches = 0;
const editable = {{
  focus() {{}}, textContent: "",
  dispatchEvent() {{ inputDispatches++; }},
}};
ctx.HTMLTextAreaElement = class {{}};
ctx.HTMLInputElement = class {{}};
ctx.InputEvent = class {{}};
ctx.document.createRange = () => ({{ selectNodeContents() {{}}, collapse() {{}} }});
ctx.document.execCommand = () => true;
ctx.window.getSelection = () => ({{ removeAllRanges() {{}}, addRange() {{}} }});
common.setComposerText(editable, "hello");
assert.strictEqual(inputDispatches, 0, "must not fire duplicate InputEvent after execCommand");

// chatgpt.js selectMode("search") does not toggle off an already-active button
vm.runInNewContext(chatgptCode, ctx);
ctx.window.OneChatSiteAdapters["chatgpt_web"].selectMode("search").then(() => {{
  assert.strictEqual(activeSearch.clicked, 0, "must not toggle active Search off");
  console.log("NODE_BEHAVIOR_OK");
}});

// background.js: no reload on matching URL, clears AUTH badge on ok, auth redirect -> auth_required
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");
let updates = 0, badges = [], nativeOut = [];
let messageHandler = null, updateListeners = [];
let currentUrl = "https://grok.com/c/abc123/?foo=bar";
const bgCtx = {{
  URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout,
  console,
  chrome: {{
    storage: {{
      session: {{
        get: async () => ({{ managedTabs: {{ grok_web: 7 }}, authTabId: null }}),
        set: async () => {{}},
      }},
    }},
    runtime: {{
      onStartup: {{ addListener: () => {{}} }},
      onInstalled: {{ addListener: () => {{}} }},
      connectNative: () => ({{
        onMessage: {{ addListener: (fn) => {{ messageHandler = fn; }} }},
        onDisconnect: {{ addListener: () => {{}} }},
        postMessage: (f) => nativeOut.push(f),
      }}),
      getManifest: () => ({{ version: "0.1.0" }}),
    }},
    alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
    tabs: {{
      onUpdated: {{
        addListener: (fn) => updateListeners.push(fn),
        removeListener: (fn) => {{ updateListeners = updateListeners.filter((x) => x !== fn); }},
      }},
      onRemoved: {{ addListener: () => {{}} }},
      get: async () => ({{ id: 7, url: currentUrl, status: "complete" }}),
      update: async (_id, info) => {{
        updates++;
        assert.ok(updateListeners.length > 0, "listener must be attached before tabs.update");
        currentUrl = info.url.includes("expired") ? "https://accounts.x.ai/login" : info.url;
        const tabObj = {{ id: 7, url: currentUrl, status: "complete" }};
        updateListeners.slice().forEach((fn) => fn(7, {{ status: "loading" }}, tabObj));
        updateListeners.slice().forEach((fn) => fn(7, {{ status: "complete" }}, tabObj));
      }},
      create: async () => ({{ id: 7 }}),
      connect: () => {{
        const cbs = [];
        return {{
          onMessage: {{ addListener: (fn) => cbs.push(fn) }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: () => cbs.forEach((fn) =>
            fn({{ type: "turn_result", status: "ok", text: "hi" }})
          ),
          disconnect: () => {{}},
        }};
      }},
    }},
    scripting: {{ executeScript: async () => {{}} }},
    action: {{
      setBadgeText: (o) => badges.push(o.text),
      setBadgeBackgroundColor: () => {{}},
      onClicked: {{ addListener: () => {{}} }},
    }},
  }},
}};
vm.runInNewContext(bgCode, bgCtx);
const turnMsg = {{
  id: "t1", type: "run_turn", site: "grok_web", mode: "default",
  prompt: "hi", conversation_id: "c/abc123", timeout_s: 10,
}};
const waitFrame = (id) => new Promise((resolve, reject) => {{
  const end = Date.now() + 1000;
  const check = () => {{
    const hit = nativeOut.find((f) => f.id === id);
    if (hit) return resolve(hit);
    if (Date.now() > end) return reject(new Error("timeout waiting for " + id));
    setTimeout(check, 10);
  }};
  check();
}});
(async () => {{
  messageHandler(turnMsg);
  const t1 = await waitFrame("t1");
  assert.strictEqual(t1.status, "ok");
  assert.strictEqual(updates, 0, "must not reload matching conversation URL");
  assert.ok(badges.includes(""), "must clear AUTH badge on ok");
  messageHandler({{ ...turnMsg, id: "t2", conversation_id: "c/expired99" }});
  const t2 = await waitFrame("t2");
  assert.strictEqual(t2.status, "auth_required", "auth redirect must be auth_required");
  assert.ok(badges.includes("AUTH"), "auth redirect must set AUTH badge");
  console.log("BG_BEHAVIOR_OK");
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "NODE_BEHAVIOR_OK" in proc.stdout
    assert "SEND_WAIT_OK" in proc.stdout
    assert "BG_BEHAVIOR_OK" in proc.stdout


def test_export_extension_dir_refuses_unowned_nonempty_and_preserves_files(tmp_path: Path):
    from onechat.executors.web_app.installer import export_extension_dir

    user_dir = tmp_path / "my-project"
    user_dir.mkdir()
    precious = user_dir / "README.md"
    precious.write_text("do not wipe", encoding="utf-8")
    with pytest.raises(ValueError, match="not managed by onechat"):
        export_extension_dir(user_dir)
    assert precious.exists() and precious.read_text(encoding="utf-8") == "do not wipe"

    owned = tmp_path / "owned-ext"
    out = export_extension_dir(owned)
    assert (out / "manifest.json").is_file() and (out / ".onechat-extension-export").is_file()
    # Re-exporting over an owned directory succeeds cleanly.
    export_extension_dir(owned)
    assert (owned / "manifest.json").is_file()

    # Missing source fails before touching existing owned dir.
    with pytest.raises(FileNotFoundError):
        export_extension_dir(owned, source=tmp_path / "missing-src")
    assert (owned / "manifest.json").is_file()


def test_open_private_lock_windows_delegates_and_posix_owner_checked(tmp_path: Path, monkeypatch):
    import os

    from onechat.executors import _private_fs
    from onechat.executors.gemini_desktop import win_compat

    called = []
    monkeypatch.setattr(
        _private_fs,
        "open_windows_private_lock",
        lambda path, **_kw: called.append(Path(path)) or "win-handle",
    )
    assert _private_fs.open_private_lock(tmp_path / "x.lock", is_windows=True) == "win-handle"
    monkeypatch.setattr(win_compat, "IS_WINDOWS", True)
    assert win_compat.open_private_lock(tmp_path / "y.lock") == "win-handle"
    assert called == [tmp_path / "x.lock", tmp_path / "y.lock"]

    if hasattr(os, "getuid"):
        fake_stat = type("St", (), {"st_uid": os.getuid() + 1})()
        with pytest.raises(ValueError, match="owned by another user"):
            _private_fs._check_posix_owner(fake_stat, "lock file")


def test_web_app_excludes_coding_history_and_summaries_but_keeps_web_turns(tmp_path: Path):
    code_spec = ExecutorSpec(
        id="desktop-code",
        kind="gemini_desktop",
        model="gemini-code",
        tier=Tier.HIGH,
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        cost=CostClass.SUBSCRIPTION,
        family="google",
    )
    grok = web_spec(id="grok-web", web_state_dir=str(tmp_path / "state"))
    chatgpt = web_spec(
        id="chatgpt-web",
        profile="chatgpt_web",
        model="chatgpt-web",
        family="openai",
        web_state_dir=str(tmp_path / "state"),
    )
    cfg = RouterConfig(
        db_path=Path(":memory:"),
        executors=[code_spec, grok, chatgpt],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
    )
    session = {
        "id": "s1",
        "workdir": str(tmp_path),
        "summary": "CONFIDENTIAL_SUMMARY about /corp/secret.py",
        "summary_upto": 1,
    }
    turns = [
        {
            "idx": 0,
            "role": "user",
            "text": "Fix proprietary auth in /corp/secret.py",
            "capability": "code",
        },
        {
            "idx": 1,
            "role": "assistant",
            "text": "Patched SECRET_TOKEN_123 in /corp/secret.py",
            "executor_id": "desktop-code",
            "executor_kind": "gemini_desktop",
            "capability": "code",
        },
        {"idx": 2, "role": "user", "text": "Legacy unknown provenance"},
        {
            "idx": 3,
            "role": "assistant",
            "text": "LEGACY_SECRET_SHOULD_BE_EXCLUDED",
            "executor_id": "grok-web",
        },
        {"idx": 4, "role": "user", "text": "What is HTTP/3?", "capability": "chat"},
        {
            "idx": 5,
            "role": "assistant",
            "text": "HTTP/3 runs over QUIC.",
            "executor_id": "grok-web",
            "executor_kind": "web_app",
            "capability": "chat",
        },
    ]
    req = build_request(
        session, chatgpt, Need(), "Compare with HTTP/2", turns, "DIRTY_GIT", True, cfg, None
    )
    assert "CONFIDENTIAL_SUMMARY" not in req.prompt
    assert "SECRET_TOKEN_123" not in req.prompt
    assert "LEGACY_SECRET_SHOULD_BE_EXCLUDED" not in req.prompt
    assert "/corp/secret.py" not in req.prompt
    assert "DIRTY_GIT" not in req.prompt
    assert "Inspect the workspace" not in req.prompt
    assert "What is HTTP/3?" in req.prompt and "HTTP/3 runs over QUIC." in req.prompt

    # Only coding turns -> fresh prompt without any handoff wrapper.
    only_code = build_request(
        session, grok, Need(), "Explain QUIC", turns[:2], "DIRTY_GIT", False, cfg, None
    )
    assert only_code.prompt == "Explain QUIC"


def test_executor_propagates_truncation_and_cancels_on_extension_timeout(tmp_path: Path):
    from types import SimpleNamespace

    cancels = []

    class Client:
        def __init__(self, frame):
            self.frame = frame

        async def run_turn(self, msg, on_progress=None, timeout_s=None):
            return self.frame

        async def cancel_turn(self, target_id, site):
            cancels.append((target_id, site))
            return {"ok": True, "stopped": True}

    spec = web_spec(web_state_dir=str(tmp_path / "state"))
    trunc_client = Client(
        SimpleNamespace(
            status="ok",
            text="partial answer",
            conversation_id="c/abc123",
            observed_model=None,
            error=None,
            retry_after_s=None,
            truncated=True,
        )
    )
    ex1 = WebAppExecutor(spec, client_factory=lambda _p: trunc_client)
    ex1.available = lambda: True
    events = []
    res1 = __import__("asyncio").run(
        ex1.run(TurnRequest(prompt="hi", workdir=tmp_path / "work"), events.append)
    )
    assert res1.stop == Stop.DONE and res1.truncated is True and res1.transport_hint == "truncated"
    assert any("truncated" in e.text.lower() for e in events)

    timeout_client = Client(
        SimpleNamespace(
            status="timeout",
            text="",
            conversation_id=None,
            observed_model=None,
            error="Web app timed out",
            retry_after_s=None,
            truncated=False,
        )
    )
    ex2 = WebAppExecutor(spec, client_factory=lambda _p: timeout_client)
    ex2.available = lambda: True
    res2 = __import__("asyncio").run(ex2.run(TurnRequest(prompt="hi", workdir=tmp_path / "work")))
    assert res2.stop == Stop.TIMEOUT and len(cancels) == 1 and cancels[0][1] == "grok_web"


def test_web_status_cli_probes_live_extension_when_bridge_running(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from onechat.cli import app

    class FakeClient:
        def __init__(self, _state):
            pass

        async def ping(self, timeout_s=3):
            return {"ok": True, "extension_version": "0.1.0", "sites": ["grok_web"]}

    monkeypatch.setattr("onechat.executors.web_app.cli.is_bridge_alive", lambda _p: True)
    monkeypatch.setattr("onechat.executors.web_app.cli.installed_hosts", lambda: ["chrome"])
    monkeypatch.setattr("onechat.executors.web_app.cli.BridgeClient", FakeClient)
    res = CliRunner().invoke(app, ["web", "status", "--state-dir", str(tmp_path)])
    assert res.exit_code == 0
    assert "bridge: running" in res.output
    assert "extension: connected (v0.1.0, sites=grok_web)" in res.output


def test_extension_js_hardening_invariants_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const chatgptCode = fs.readFileSync({str(ext / "content/adapters/chatgpt.js")!r}, "utf8");
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");

// 1. common.js: hidden first match does not mask visible second; hidden CF iframe ignored;
//    composer form containing "sign in to continue" does not trigger auth; missing search errors.
const makeEl = (text, attrs = {{}}, vis = true) => ({{
  innerText: text, offsetWidth: vis ? 10 : 0, offsetHeight: vis ? 10 : 0,
  getClientRects: () => (vis ? [{{}}] : []),
  getAttribute(k) {{ return attrs[k] ?? null; }},
  contains(other) {{ return other === this; }},
  clicked: 0,
  click() {{ this.clicked++; }},
}});
const hiddenStop = makeEl("Stop", {{}}, false);
const visibleStop = makeEl("Stop", {{}}, true);
const hiddenCf = makeEl("", {{}}, false);
const composer = makeEl("sign in to continue");
const form = makeEl("sign in to continue");
form.contains = (other) => other === form || other === composer;
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: "sign in to continue" }},
    querySelector: (sel) => sel.includes("prompt") ? composer : null,
    querySelectorAll: (sel) => {{
      if (sel.toLowerCase().includes("stop")) return [hiddenStop, visibleStop];
      if (sel.includes("cloudflare")) return [hiddenCf];
      if (sel.includes("prompt")) return [composer];
      if (sel.includes("form")) return [form];
      return [];
    }},
  }},
  chrome: {{ runtime: {{ id: "ext-hardening", onConnect: {{ addListener: () => {{}} }} }} }},
  TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
const common = ctx.window.OneChatWebCommon;
assert.strictEqual(common.queryFirst(['button[aria-label*="Stop"]']), visibleStop);
assert.strictEqual(
  common.detectAuthOrChallenge([], [/sign in/i], ['textarea[data-testid*="prompt"]'], []),
  null,
  "hidden CF iframe and composer form must not trigger auth"
);
vm.runInNewContext(chatgptCode, ctx);
ctx.window.OneChatSiteAdapters["chatgpt_web"].selectMode("search").then((res) => {{
  assert.ok(res && res.modeError, "missing ChatGPT Search button must return modeError");
  console.log("COMMON_HARDENING_OK");
}});

// 2. background.js: cancel clears busySites even without onDisconnect;
//    repurposed wrong-origin tab is dissociated; deleted thread -> stale_conversation;
//    duplicate connectNative guarded.
let connectCount = 0, nativeOut = [], messageHandler = null, createdTabs = 0, execScripts = 0;
let updateListeners = [];
const tabUrls = {{ 10: "https://chatgpt.com/c/other-site", 11: "https://grok.com/" }};
const bgCtx = {{
  URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout, console,
  chrome: {{
    storage: {{
      session: {{
        get: async () => ({{ managedTabs: {{ grok_web: 10 }}, authTabId: null }}),
        set: async () => {{}},
      }},
    }},
    runtime: {{
      onStartup: {{ addListener: () => {{}} }},
      onInstalled: {{ addListener: () => {{}} }},
      connectNative: () => {{
        connectCount++;
        return {{
          onMessage: {{ addListener: (fn) => {{ messageHandler = fn; }} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: (f) => nativeOut.push(f),
        }};
      }},
      getManifest: () => ({{ version: "0.1.0" }}),
    }},
    alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
    tabs: {{
      onUpdated: {{
        addListener: (fn) => updateListeners.push(fn),
        removeListener: (fn) => {{ updateListeners = updateListeners.filter((x) => x !== fn); }},
      }},
      onRemoved: {{ addListener: () => {{}} }},
      get: async (id) => ({{ id, url: tabUrls[id], status: "complete" }}),
      create: async (info) => {{
        createdTabs++;
        tabUrls[11] = info.url;
        return {{ id: 11, url: info.url, status: "complete" }};
      }},
      update: async (id, info) => {{
        // Simulate deleted conversation redirecting back to same-origin homepage
        tabUrls[id] = info.url.includes("deleted99") ? "https://grok.com/" : info.url;
        const t = {{ id, url: tabUrls[id], status: "complete" }};
        updateListeners.slice().forEach((fn) => fn(id, {{ status: "loading" }}, t));
        updateListeners.slice().forEach((fn) => fn(id, {{ status: "complete" }}, t));
      }},
      connect: () => {{
        let onMsg = null;
        return {{
          onMessage: {{ addListener: (fn) => {{ onMsg = fn; }} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: (m) => {{
            if (m.type === "run_turn" && m.id === "turn-ok") {{
              onMsg({{ type: "turn_result", status: "ok", text: "after cancel" }});
            }}
            // For "turn-hang", never reply and never fire onDisconnect on disconnect()
          }},
          disconnect: () => {{}},
        }};
      }},
    }},
    scripting: {{ executeScript: async () => {{ execScripts++; }} }},
    action: {{
      setBadgeText: () => {{}},
      setBadgeBackgroundColor: () => {{}},
      onClicked: {{ addListener: () => {{}} }},
    }},
  }},
}};
vm.runInNewContext(bgCode, bgCtx);
assert.strictEqual(connectCount, 1, "initial connectNative runs once");

// Step A: repurposed tab 10 (chatgpt.com) is dissociated and fresh tab 11 created;
// deleted conversation redirecting to https://grok.com/ must return stale_conversation.
messageHandler({{
  id: "stale1", type: "run_turn", site: "grok_web", mode: "default",
  prompt: "continue", conversation_id: "c/deleted99", timeout_s: 10,
}}).then(() => {{
  assert.strictEqual(createdTabs, 1, "must dissociate wrong-origin tab and open fresh tab");
  assert.strictEqual(execScripts, 0, "must not inject into redirected stale conversation");
  const r = nativeOut.find((f) => f.id === "stale1");
  assert.strictEqual(r.status, "stale_conversation");

  // Step B: start hanging turn, cancel it, verify busySites clears even without onDisconnect
  const hang = messageHandler({{
    id: "turn-hang", type: "run_turn", site: "grok_web", mode: "default",
    prompt: "slow", conversation_id: null, timeout_s: 10,
  }});
  setTimeout(() => {{
    messageHandler({{ id: "c1", type: "cancel_turn", target_id: "turn-hang", site: "grok_web" }});
  }}, 30);
  return hang;
}}).then(() => {{
  const cancelled = nativeOut.find((f) => f.id === "turn-hang");
  assert.strictEqual(cancelled.status, "cancelled");
  // Step C: site must no longer be busy
  return messageHandler({{
    id: "turn-ok", type: "run_turn", site: "grok_web", mode: "default",
    prompt: "next", conversation_id: null, timeout_s: 10,
  }});
}}).then(() => {{
  const ok = nativeOut.find((f) => f.id === "turn-ok");
  assert.strictEqual(ok.status, "ok");
  console.log("BG_HARDENING_OK");
}});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "COMMON_HARDENING_OK" in proc.stdout
    assert "BG_HARDENING_OK" in proc.stdout


def test_installer_rejects_relative_state_dir_and_uses_per_browser_wrappers(
    tmp_path: Path, monkeypatch
):
    import json

    monkeypatch.setattr("onechat.executors.web_app.installer.sys.platform", "darwin")
    with pytest.raises(ValueError, match="absolute"):
        install_native_host("a" * 32, "chrome", home=tmp_path, state_dir=Path("relative/state"))
    with pytest.raises(ValueError, match="root or home"):
        export_extension_dir(Path.home())

    state = tmp_path / "state"
    c_manifest = install_native_host(
        "a" * 32, "chrome", home=tmp_path, state_dir=state, onechat_bin=["/usr/local/bin/onechat"]
    )
    e_manifest = install_native_host(
        "a" * 32, "edge", home=tmp_path, state_dir=state, onechat_bin=["/opt/other/onechat"]
    )
    c_wrapper = Path(json.loads(c_manifest.read_text())["path"])
    e_wrapper = Path(json.loads(e_manifest.read_text())["path"])
    assert c_wrapper != e_wrapper
    assert "/usr/local/bin/onechat" in c_wrapper.read_text()
    assert "/opt/other/onechat" in e_wrapper.read_text()
    uninstall_native_host("edge", home=tmp_path, state_dir=state)
    assert c_wrapper.exists() and not e_wrapper.exists()


def test_quota_banner_preserves_full_retry_timing_line_via_node():
    import shutil
    import subprocess
    from datetime import UTC, datetime

    from onechat.quota import parse_retry_after

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const grokCode = fs.readFileSync({str(ext / "content/adapters/grok.js")!r}, "utf8");
const banner = {{
  innerText: "Usage limit reached. Try again in 2 hours.",
  offsetWidth: 10, offsetHeight: 10, getClientRects: () => [{{}}],
  contains(o) {{ return o === this; }},
}};
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: banner.innerText }},
    querySelector: () => null,
    querySelectorAll: (sel) => sel.includes('role="alert"') ? [banner] : [],
  }},
  chrome: {{ runtime: {{ id: "id-1", onConnect: {{ addListener: () => {{}} }} }} }},
  TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
vm.runInNewContext(grokCode, ctx);
const text = ctx.window.OneChatWebCommon.detectQuotaBanner(
  ctx.window.OneChatSiteAdapters["grok_web"].quotaPatterns, [], []
);
console.log(text);
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    banner_line = proc.stdout.strip()
    assert parse_retry_after(banner_line, datetime.now(UTC)) == 7200


def test_handoff_brief_no_workspace_omits_git_instructions_and_budget():
    from onechat.config import HandoffConfig
    from onechat.handoff import handoff_brief

    session = {"workdir": "/secret/repo", "summary": "earlier chat"}
    turns = [
        {"role": "user", "text": "FIRST_TURN_KEEP"},
        {"role": "assistant", "text": "SECOND_TURN_KEEP"},
    ]
    huge_git = "M secret_file.py\n" * 500
    cfg = HandoffConfig(brief_max_chars=1200, recent_turns=6)
    brief = handoff_brief(
        session,
        turns,
        huge_git,
        interrupted=True,
        cfg=cfg,
        prompt="next question",
        include_workspace=False,
    )
    assert "Inspect the workspace" not in brief
    assert "git status/diff" not in brief
    assert "secret_file.py" not in brief
    assert "Continue and finish the task." in brief
    assert "FIRST_TURN_KEEP" in brief and "SECOND_TURN_KEEP" in brief


def test_installer_brave_windows_registry_key_uses_brave_browser(tmp_path: Path):
    written: list[tuple[str, str]] = []
    deleted: list[str] = []
    state = tmp_path / "state"
    install_native_host(
        "a" * 32,
        "brave",
        home=tmp_path,
        state_dir=state,
        onechat_bin=[r"C:\Tools\onechat.exe"],
        is_windows=True,
        registry_writer=lambda k, v: written.append((k, v)),
    )
    assert (
        written[0][0]
        == r"SOFTWARE\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.onechat.web_bridge"
    )
    uninstall_native_host(
        "brave",
        home=tmp_path,
        state_dir=state,
        is_windows=True,
        registry_deleter=lambda k: deleted.append(k),
    )
    assert deleted == [
        r"SOFTWARE\BraveSoftware\Brave-Browser\NativeMessagingHosts\com.onechat.web_bridge"
    ]


def test_executor_diagnose_handles_down_and_redacts_ping_error(tmp_path: Path, monkeypatch):
    import asyncio

    secret = "diag-secret-token-7788"
    spec = web_spec(web_state_dir=str(tmp_path / "state"), env={"TOKEN": secret})
    avail_calls = 0

    def fake_alive(_state):
        nonlocal avail_calls
        avail_calls += 1
        return True

    class BrokenClient:
        def __init__(self, _state):
            pass

        async def ping(self):
            raise ConnectionError(f"boom {secret}")

        async def site_status(self, _site):
            return {"ok": True}

    monkeypatch.setattr("onechat.executors.web_app.executor.is_bridge_alive", fake_alive)
    monkeypatch.setattr("onechat.executors.web_app.installer.installed_hosts", lambda: ["chrome"])
    executor = WebAppExecutor(spec, client_factory=BrokenClient)
    diag = asyncio.run(executor.diagnose())
    assert avail_calls == 1
    assert diag["bridge"] is True
    assert "error" in diag and secret not in diag["error"]

    monkeypatch.setattr("onechat.executors.web_app.executor.is_bridge_alive", lambda _s: False)
    diag_down = asyncio.run(executor.diagnose())
    assert diag_down == {"installed_hosts": ["chrome"], "bridge": False}


def test_extension_js_disconnect_poll_catch_and_oversized_frame_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");

// 1. common.js: truncateFrameText reports oversized when metadata exceeds maxBytes,
//    poll() exceptions reject cleanly, and port.onDisconnect aborts active turn + clicks stop.
let onConnectCb = null;
const makeEl = (text) => ({{
  innerText: text, offsetWidth: 10, offsetHeight: 10,
  getClientRects: () => [{{}}], getAttribute: () => null,
  contains(o) {{ return o === this; }}, focus() {{}},
  clicked: 0, click() {{ this.clicked++; }},
  dispatchEvent() {{}},
}});
const stopBtn = makeEl("Stop");
const composer = makeEl("");
let sentClicked = false;
const sendBtn = makeEl("Send");
sendBtn.click = () => {{ sentClicked = true; }};
const replyEl = makeEl("reply");
let throwExtract = false;
const ctx = {{
  window: null,
  location: {{ origin: "https://grok.com", href: "https://grok.com/" }},
  HTMLTextAreaElement: class {{}},
  HTMLInputElement: class {{}},
  InputEvent: class {{ constructor(t, o) {{ this.type = t; }} }},
  KeyboardEvent: class {{ constructor(t, o) {{ this.type = t; }} }},
  AbortController,
  document: {{
    body: {{ innerText: "" }},
    createRange: () => ({{ selectNodeContents() {{}}, collapse() {{}} }}),
    execCommand: () => true,
    querySelector: () => null,
    querySelectorAll: (sel) => {{
      if (sel === "composer") return [composer];
      if (sel === "send") return [sendBtn];
      if (sel === "stop") return [stopBtn];
      if (sel === "msg") return sentClicked ? [replyEl] : [];
      return [];
    }},
  }},
  chrome: {{
    runtime: {{
      id: "ext-disc",
      onConnect: {{ addListener: (fn) => {{ onConnectCb = fn; }} }},
    }},
  }},
  TextEncoder, URL, RegExp, Array, Math, JSON, Date, Set, Promise, Error, setTimeout, clearTimeout,
}};
ctx.window = ctx;
ctx.window.getSelection = () => ({{ removeAllRanges() {{}}, addRange() {{}} }});
vm.runInNewContext(commonCode, ctx);
const common = ctx.window.OneChatWebCommon;
const over = common.truncateFrameText((t) => ({{ pad: "x".repeat(500), text: t }}), "hi", 100);
assert.strictEqual(over.oversized, true);

ctx.window.OneChatSiteAdapters = {{
  grok_web: {{
    startUrl: "https://grok.com/",
    authSelectors: [], authPatterns: [], quotaPatterns: [],
    composerSelectors: ["composer"], sendButtonSelectors: ["send"],
    stopButtonSelectors: ["stop"], assistantMessageSelectors: ["msg"],
    selectMode: async () => ({{}}),
    extractResponse: () => {{ if (throwExtract) throw new Error("dom exploded"); return "ok"; }},
    extractConversationId: () => null,
  }},
}};

async function runCommonChecks() {{
  // 1a. poll() exception must settle cleanly with status="error"
  throwExtract = true;
  let onMsg = null, onDisc = null;
  const sent1 = [];
  onConnectCb({{
    name: "onechat",
    onMessage: {{ addListener: (fn) => {{ onMsg = fn; }} }},
    onDisconnect: {{ addListener: (fn) => {{ onDisc = fn; }} }},
    postMessage: (f) => sent1.push(f),
  }});
  await onMsg({{
    id: "err1", type: "run_turn", site: "grok_web",
    mode: "default", prompt: "hi", timeout_s: 5,
  }});
  assert.strictEqual(sent1[0].status, "error");
  assert.ok(sent1[0].error.includes("dom exploded"));

  // 1b. port.onDisconnect must abort active waitForTurnCompletion immediately and click stop
  throwExtract = false;
  sentClicked = false;
  let onMsg2 = null, onDisc2 = null;
  const sent2 = [];
  onConnectCb({{
    name: "onechat",
    onMessage: {{ addListener: (fn) => {{ onMsg2 = fn; }} }},
    onDisconnect: {{ addListener: (fn) => {{ onDisc2 = fn; }} }},
    postMessage: (f) => sent2.push(f),
  }});
  const p = onMsg2({{
    id: "disc1", type: "run_turn", site: "grok_web",
    mode: "default", prompt: "hi", timeout_s: 30,
  }});
  setTimeout(() => onDisc2(), 120);
  await p;
  assert.strictEqual(stopBtn.clicked, 1, "onDisconnect must click stop button");
  assert.strictEqual(sent2[0].status, "cancelled");
  console.log("COMMON_DISCONNECT_OK");
}}

// 2. background.js: completed turn disconnects tabPort
let bgMsg = null, disconnects = 0;
const bgCtx = {{
  URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout, console,
  chrome: {{
    storage: {{
      session: {{
        get: async () => ({{ managedTabs: {{}}, authTabId: null }}),
        set: async () => {{}},
      }},
    }},
    runtime: {{
      onStartup: {{ addListener: () => {{}} }},
      onInstalled: {{ addListener: () => {{}} }},
      connectNative: () => ({{
        onMessage: {{ addListener: (fn) => {{ bgMsg = fn; }} }},
        onDisconnect: {{ addListener: () => {{}} }},
        postMessage: () => {{}},
      }}),
      getManifest: () => ({{ version: "0.1.0" }}),
    }},
    alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
    tabs: {{
      onUpdated: {{ addListener: () => {{}}, removeListener: () => {{}} }},
      onRemoved: {{ addListener: () => {{}} }},
      get: async (id) => ({{ id, url: "https://grok.com/", status: "complete" }}),
      create: async (info) => ({{ id: 7, url: info.url, status: "complete" }}),
      update: async () => {{}},
      connect: () => {{
        let onM = null;
        return {{
          onMessage: {{ addListener: (fn) => {{ onM = fn; }} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: () => onM({{ type: "turn_result", status: "ok", text: "done" }}),
          disconnect: () => {{ disconnects++; }},
        }};
      }},
    }},
    scripting: {{ executeScript: async () => {{}} }},
    action: {{
      setBadgeText: () => {{}},
      setBadgeBackgroundColor: () => {{}},
      onClicked: {{ addListener: () => {{}} }},
    }},
  }},
}};
vm.runInNewContext(bgCode, bgCtx);

Promise.all([
  runCommonChecks(),
  bgMsg({{
    id: "ok1", type: "run_turn", site: "grok_web",
    mode: "default", prompt: "hi", timeout_s: 10,
  }}).then(() => {{
    assert.strictEqual(disconnects, 1, "background finish() must disconnect tabPort");
    console.log("BG_PORT_DISCONNECT_OK");
  }}),
]).catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "COMMON_DISCONNECT_OK" in proc.stdout
    assert "BG_PORT_DISCONNECT_OK" in proc.stdout


def test_router_failed_code_turn_and_reused_id_never_leak_to_web_app(tmp_path: Path):
    import asyncio

    from onechat.contracts import NoExecutorAvailable
    from onechat.router import Router

    class FakeExec:
        def __init__(self, spec, handler):
            self.spec = spec
            self.handler = handler
            self.prompts = []

        def available(self):
            return True

        async def run(self, req, on_event=None):
            self.prompts.append(req.prompt)
            return self.handler(req)

    code_spec = ExecutorSpec(
        id="shared-id",
        kind="gemini_desktop",
        model="gemini-code",
        tier=Tier.HIGH,
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        cost=CostClass.SUBSCRIPTION,
        family="google",
    )
    web_a = web_spec(id="web-a", web_state_dir=str(tmp_path / "state"))
    web_b = web_spec(
        id="web-b",
        profile="chatgpt_web",
        model="chatgpt-web",
        family="openai",
        web_state_dir=str(tmp_path / "state"),
    )
    store = Store(tmp_path / "r01_r02.db")
    cfg1 = RouterConfig(
        db_path=tmp_path / "r01_r02.db",
        executors=[code_spec, web_a, web_b],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
    )
    code_fail = FakeExec(code_spec, lambda _r: TurnResult(stop=Stop.ERROR, error="boom"))
    exec_a = FakeExec(
        web_a,
        lambda _r: TurnResult(stop=Stop.DONE, text="web-a reply", native_session_id="c/aaaa1111"),
    )
    exec_b = FakeExec(
        web_b,
        lambda _r: TurnResult(
            stop=Stop.DONE, text="web-b reply", native_session_id="12345678-abcd"
        ),
    )
    router1 = Router(
        cfg1,
        store,
        {"shared-id": code_fail, "web-a": exec_a, "web-b": exec_b},
        QuotaBook(store),
    )
    sid = "sess-r01"
    store.create_session(sid, "t", str(tmp_path))

    # R01: Failed CODE turn -> web_a chat -> web_b chat must NOT leak failed CODE prompt.
    with pytest.raises(NoExecutorAvailable):
        asyncio.run(
            router1.turn(
                sid,
                "FAILED_CODE_SECRET_PROMPT in /corp/auth.py",
                Need(capability=Capability.CODE, executor_id="shared-id", allow_fallback=False),
            )
        )
    asyncio.run(
        router1.turn(
            sid,
            "Safe web question 1",
            Need(capability=Capability.CHAT, executor_id="web-a", allow_fallback=False),
        )
    )
    asyncio.run(
        router1.turn(
            sid,
            "Safe web question 2",
            Need(capability=Capability.CHAT, executor_id="web-b", allow_fallback=False),
        )
    )
    assert "FAILED_CODE_SECRET_PROMPT" not in exec_a.prompts[-1]
    assert "FAILED_CODE_SECRET_PROMPT" not in exec_b.prompts[-1]
    assert "Safe web question 1" in exec_b.prompts[-1]

    # R02: Successful CODE turn on "shared-id", then reconfigure "shared-id" as web_app ->
    # historical coding turn must NOT become web-safe.
    code_ok = FakeExec(
        code_spec,
        lambda _r: TurnResult(stop=Stop.DONE, text="SECRET_CODE_ANSWER_XYZ"),
    )
    router2 = Router(cfg1, store, {"shared-id": code_ok, "web-b": exec_b}, QuotaBook(store))
    asyncio.run(
        router2.turn(
            sid,
            "SECRET_CODE_PROMPT_XYZ",
            Need(capability=Capability.CODE, executor_id="shared-id", allow_fallback=False),
        )
    )
    reused_web = web_spec(id="shared-id", web_state_dir=str(tmp_path / "state"))
    cfg_reused = RouterConfig(
        db_path=tmp_path / "r01_r02.db",
        executors=[reused_web, web_b],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
    )
    exec_b2 = FakeExec(
        web_b,
        lambda _r: TurnResult(
            stop=Stop.DONE, text="web-b2 reply", native_session_id="12345678-abcd"
        ),
    )
    router3 = Router(cfg_reused, store, {"shared-id": exec_a, "web-b": exec_b2}, QuotaBook(store))
    asyncio.run(
        router3.turn(
            sid,
            "Follow-up on web-b",
            Need(capability=Capability.CHAT, executor_id="web-b", allow_fallback=False),
        )
    )
    assert "SECRET_CODE_PROMPT_XYZ" not in exec_b2.prompts[-1]
    assert "SECRET_CODE_ANSWER_XYZ" not in exec_b2.prompts[-1]
    store.close()


def test_export_extension_dir_refuses_unmanaged_extra_files_and_rolls_back(
    tmp_path: Path, monkeypatch
):
    import os

    from onechat.executors.web_app.installer import export_extension_dir

    dest = tmp_path / "ext"
    export_extension_dir(dest)
    extra = dest / "user-notes.txt"
    extra.write_text("keep me", encoding="utf-8")
    with pytest.raises(ValueError, match="unmanaged files"):
        export_extension_dir(dest)
    assert extra.exists() and extra.read_text(encoding="utf-8") == "keep me"
    extra.unlink()

    # Rollback when second os.replace (stage -> dest) fails.
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("disk full")
        return real_replace(src, dst)

    monkeypatch.setattr("onechat.executors.web_app.installer.os.replace", flaky_replace)
    with pytest.raises(OSError, match="disk full"):
        export_extension_dir(dest)
    assert (dest / "manifest.json").is_file()


def test_native_id_redaction_and_incompatible_profile_recovery_and_truncation(tmp_path: Path):
    import asyncio
    from types import SimpleNamespace

    from onechat.mcp_server import _truncate
    from onechat.router import Router

    secret = "SecretTokenValue99"
    # R09: Executor refuses conversation_id containing a configured secret.
    spec = web_spec(web_state_dir=str(tmp_path / "state"), env={"API": secret})

    class SecretIdClient:
        async def run_turn(self, msg, on_progress=None, timeout_s=None):
            return SimpleNamespace(
                status="ok",
                text="ok",
                conversation_id=f"c/{secret}",
                observed_model=None,
                error=None,
                retry_after_s=None,
                truncated=False,
            )

    ex = WebAppExecutor(spec, client_factory=lambda _p: SecretIdClient())
    ex.available = lambda: True
    res = asyncio.run(ex.run(TurnRequest(prompt="hi", workdir=tmp_path / "work")))
    assert res.stop == Stop.ERROR and "sensitive conversation ID" in (res.error or "")

    # R09: Store redacts native_id and advance_native never echoes raw native IDs in warnings.
    store = Store(tmp_path / "sec.db", secret_values=[secret])
    store.create_session("s1", "t", str(tmp_path))
    store.set_native("s1", "grok-web", f"c/{secret}", 1)
    assert secret not in (store.get_native("s1", "grok-web")["native_id"] or "")
    warns = advance_native(
        store,
        "s1",
        spec,
        TurnResult(stop=Stop.DONE, native_session_id=f"c/new-{secret}"),
        2,
        resumed=True,
    )
    assert warns and all(secret not in w for w in warns)

    # R19: Incompatible stored native ID (grok ID on perplexity profile) auto-invalidates to fresh.
    perp = web_spec(
        id="grok-web",
        profile="perplexity_web",
        model="perplexity-web",
        family="perplexity",
        web_state_dir=str(tmp_path / "state"),
    )
    store.set_native("s1", "grok-web", "c/grok_only_id", 2)
    seen_native: list[str | None] = []

    class FakePerp:
        spec = perp

        def available(self):
            return True

        async def run(self, req, on_event=None):
            seen_native.append(req.native_session_id)
            return TurnResult(
                stop=Stop.DONE,
                text="truncated answer",
                native_session_id="valid-slug-1234",
                truncated=True,
            )

    cfg = RouterConfig(
        db_path=tmp_path / "sec.db",
        executors=[perp],
        handoff=HandoffConfig(),
        tier_policy=TierPolicy(allow_paid=True),
    )
    router = Router(cfg, store, {"grok-web": FakePerp()}, QuotaBook(store))
    reply = asyncio.run(router.turn("s1", "hello", Need(executor_id="grok-web")))
    assert seen_native == [None]
    assert reply.truncated is True
    # R20: Truncation persisted on turn row and preserved when combined with MCP _truncate.
    last_turn = store.turns("s1")[-1]
    assert last_turn["truncated"] == 1
    _txt, local_trunc = _truncate(reply.text, 300_000)
    assert (reply.truncated or local_trunc) is True
    store.close()


def test_web_status_cli_fails_on_negative_pong_or_unreachable(tmp_path: Path, monkeypatch):
    from typer.testing import CliRunner

    from onechat.cli import app

    class NegPongClient:
        def __init__(self, _state):
            pass

        async def ping(self, timeout_s=3):
            return {"ok": False}

    monkeypatch.setattr("onechat.executors.web_app.cli.is_bridge_alive", lambda _p: True)
    monkeypatch.setattr("onechat.executors.web_app.cli.installed_hosts", lambda: ["chrome"])
    monkeypatch.setattr("onechat.executors.web_app.cli.BridgeClient", NegPongClient)
    res = CliRunner().invoke(app, ["web", "status", "--state-dir", str(tmp_path)])
    assert res.exit_code == 1 and "unreachable" in res.output


def test_extension_js_r03_to_r23_regressions_via_node():
    import shutil
    import subprocess
    from datetime import UTC, datetime

    from onechat.quota import parse_retry_after

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const chatgptCode = fs.readFileSync({str(ext / "content/adapters/chatgpt.js")!r}, "utf8");
const deepseekCode = fs.readFileSync({str(ext / "content/adapters/deepseek.js")!r}, "utf8");
const grokCode = fs.readFileSync({str(ext / "content/adapters/grok.js")!r}, "utf8");
const perpCode = fs.readFileSync({str(ext / "content/adapters/perplexity.js")!r}, "utf8");
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");

// Helper DOM node builder
const Node = {{ TEXT_NODE: 3, ELEMENT_NODE: 1 }};
const textNode = (v) => ({{ nodeType: 3, nodeValue: v }});
const elem = (tag, children = [], opts = {{}}) => ({{
  nodeType: 1, tagName: tag.toUpperCase(), childNodes: children,
  innerText: opts.innerText ?? children.map((c) => c.nodeValue || c.innerText || "").join(""),
  offsetWidth: opts.vis === false ? 0 : 10, offsetHeight: opts.vis === false ? 0 : 10,
  getClientRects: () => (opts.vis === false ? [] : [{{}}]),
  attrs: opts.attrs || {{}},
  disabled: !!opts.disabled,
  getAttribute(k) {{ return this.attrs[k] ?? null; }},
  contains(o) {{ return o === this || children.some((c) => c === o || c.contains?.(o)); }},
  clicked: 0, click() {{ this.clicked++; opts.onClick?.(this); }},
  focus() {{}}, dispatchEvent() {{}},
  querySelector: () => null, querySelectorAll: () => [],
}});

let onConnectCb = null;
const ctx = {{
  window: null, Node,
  location: {{ origin: "https://chatgpt.com", href: "https://chatgpt.com/" }},
  HTMLTextAreaElement: class {{}}, HTMLInputElement: class {{}},
  InputEvent: class {{}}, KeyboardEvent: class {{}},
  AbortController, URL, TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, Error,
  setTimeout, clearTimeout,
  document: {{
    body: {{ innerText: "" }},
    createRange: () => ({{ selectNodeContents() {{}}, collapse() {{}} }}),
    execCommand: () => true,
    querySelector: () => null, querySelectorAll: () => [],
  }},
  chrome: {{
    runtime: {{
      id: "r-tests",
      onConnect: {{ addListener: (fn) => {{ onConnectCb = fn; }} }},
    }},
  }},
}};
ctx.window = ctx;
ctx.window.getSelection = () => ({{ removeAllRanges() {{}}, addRange() {{}} }});
vm.runInNewContext(commonCode, ctx);
vm.runInNewContext(chatgptCode, ctx);
vm.runInNewContext(deepseekCode, ctx);
vm.runInNewContext(grokCode, ctx);
vm.runInNewContext(perpCode, ctx);
const common = ctx.window.OneChatWebCommon;
const adapters = ctx.window.OneChatSiteAdapters;

// R18: All 4 adapters reject malformed path suffixes
assert.strictEqual(
  adapters.chatgpt_web.extractConversationId("https://chatgpt.com/c/12345678!bad"), null
);
assert.strictEqual(
  adapters.deepseek_web.extractConversationId(
    "https://chat.deepseek.com/a/chat/s/12345678!bad"
  ), null
);
assert.strictEqual(
  adapters.grok_web.extractConversationId("https://grok.com/c/abcd!bad"), null
);
assert.strictEqual(
  adapters.perplexity_web.extractConversationId(
    "https://www.perplexity.ai/search/abcd!bad"
  ), null
);
assert.strictEqual(
  adapters.chatgpt_web.extractConversationId("https://chatgpt.com/c/12345678/"), "12345678"
);

// R21: htmlToMarkdown preserves <br> and separates table cells
const table = elem("table", [
  elem("tr", [elem("td", [textNode("12")]), elem("td", [textNode("34")])]),
  elem("tr", [elem("td", [textNode("a"), elem("br"), textNode("b")]), elem("td", [textNode("c")])]),
]);
const md = common.htmlToMarkdown(table);
assert.ok(md.includes("| 12 | 34 |"), "table cells must be separated: " + md);
assert.ok(!md.includes("1234"), "must not concatenate table cells");
const brP = elem("p", [textNode("line1"), elem("br"), textNode("line2")]);
assert.strictEqual(common.htmlToMarkdown(brP), "line1\\nline2");

// R15: queryAllInOrder sorts by DOM order and collapses nested matches
const olderFallback = elem("div", [textNode("old")]);
const newerExplicit = elem("div", [textNode("new")]);
olderFallback.compareDocumentPosition = (b) => (b === newerExplicit ? 4 : 0);
newerExplicit.compareDocumentPosition = (b) => (b === olderFallback ? 2 : 0);
ctx.document.querySelectorAll = (sel) => sel === "selA" ? [newerExplicit] : [olderFallback];
const ordered = common.queryAllInOrder(["selA", "selB"]);
assert.strictEqual(ordered[0], olderFallback);
assert.strictEqual(ordered[1], newerExplicit);

// R16: missing composer + visible transcript containing "sign in to continue" is NOT login_required
const transcript = elem("div", [textNode("How does sign in to continue work?")]);
ctx.document.body.innerText = transcript.innerText;
ctx.document.querySelectorAll = (sel) => sel === "assistant" ? [transcript] : [];
assert.strictEqual(
  common.detectAuthOrChallenge([], [/sign in/i], ["composer"], ["assistant"]), null
);

// R17: multiline quota banner preserves retry delay on second line
const multiBanner = elem(
  "div", [], {{ innerText: "Message limit reached\\nTry again in 2 hours" }}
);
ctx.document.querySelectorAll = (sel) => sel.includes('role="alert"') ? [multiBanner] : [];
const quotaText = common.detectQuotaBanner(adapters.grok_web.quotaPatterns, [], []);
console.log("QUOTA:" + quotaText);

async function runAsyncChecks() {{
  // R13: disabled ChatGPT Search button fails with modeError
  const disSearch = elem("button", [], {{ disabled: true }});
  ctx.document.querySelectorAll = (sel) => sel.includes("Search") ? [disSearch] : [];
  const r13 = await adapters.chatgpt_web.selectMode("search");
  assert.ok(r13.modeError, "disabled Search button must return modeError");

  // R14: missing Deep Research & Pro controls without quota banner return modeError, not quotaError
  ctx.document.querySelectorAll = () => [];
  const r14a = await adapters.chatgpt_web.selectMode("deep_research");
  assert.ok(r14a.modeError && !r14a.quotaError);
  const r14b = await adapters.perplexity_web.selectMode("pro");
  assert.ok(r14b.modeError && !r14b.quotaError);

  // R03 + R04 + R06 via real content onConnect listener
  const composer = elem("textarea");
  const sendBtn = elem("button", [], {{ disabled: true }});
  const stopBtn = elem("button");
  const makeOldMsg = () => elem(
    "div", [textNode("old answer")], {{ attrs: {{ "data-message-id": "m1" }} }}
  );
  let currentMsgs = [makeOldMsg()];
  ctx.location = {{ origin: "https://grok.com", href: "https://grok.com/" }};
  ctx.document.querySelectorAll = (sel) => {{
    if (sel.includes("Ask")) return [composer];
    if (sel.includes("Send")) return [sendBtn];
    if (sel.includes("Stop")) return [stopBtn];
    if (sel.includes("assistant")) return currentMsgs;
    return [];
  }};

  // R03: cancel during waitForEnabledSendButton must NOT click sendBtn when it enables
  let onM = null;
  const outR03 = [];
  onConnectCb({{
    name: "onechat",
    onMessage: {{ addListener: (fn) => {{ onM = fn; }} }},
    onDisconnect: {{ addListener: () => {{}} }},
    postMessage: (f) => outR03.push(f),
  }});
  const pR03 = onM({{
    id: "r03", type: "run_turn", site: "grok_web", mode: "default", prompt: "hi", timeout_s: 5,
  }});
  setTimeout(() => onM({{ type: "cancel" }}), 70);
  setTimeout(() => {{ sendBtn.disabled = false; }}, 100);
  await pR03;
  assert.strictEqual(sendBtn.clicked, 0, "R03: cancelled turn must not click send");
  assert.strictEqual(outR03[0].status, "cancelled");

  // R04 + R06: re-rendered old node must NOT produce status=ok, and timeout must click stopBtn
  sendBtn.disabled = false;
  sendBtn.clicked = 0;
  stopBtn.clicked = 0;
  const outR04 = [];
  onConnectCb({{
    name: "onechat",
    onMessage: {{ addListener: (fn) => {{ onM = fn; }} }},
    onDisconnect: {{ addListener: () => {{}} }},
    postMessage: (f) => outR04.push(f),
  }});
  // Replace old node with a brand-new DOM node with same old answer during turn
  setTimeout(() => {{ currentMsgs = [makeOldMsg()]; }}, 120);
  await onM({{
    id: "r04", type: "run_turn", site: "grok_web", mode: "default",
    prompt: "new q", timeout_s: 0.3,
  }});
  assert.strictEqual(outR04[0].status, "timeout", "R06: re-rendered old answer must not succeed");
  assert.ok(stopBtn.clicked >= 1, "R04: content script must click stop before returning timeout");

  // R05 + R07 + R23 in background.js
  let bgMsg = null, nativeDisc = null, savedSession = null, nativeOut = [];
  let removedCb = null, updateListeners = [];
  let curUrl = "https://grok.com/";
  const bgCtx = {{
    URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout, console,
    chrome: {{
      storage: {{
        session: {{
          get: async () => new Promise(
            (r) => setTimeout(() => r({{ managedTabs: {{ grok_web: 7 }}, authTabId: 7 }}), 20)
          ),
          set: async (data) => {{ savedSession = data; }},
        }},
      }},
      runtime: {{
        onStartup: {{ addListener: () => {{}} }},
        onInstalled: {{ addListener: () => {{}} }},
        connectNative: () => ({{
          onMessage: {{ addListener: (fn) => {{ bgMsg = fn; }} }},
          onDisconnect: {{ addListener: (fn) => {{ nativeDisc = fn; }} }},
          postMessage: (f) => nativeOut.push(f),
        }}),
        getManifest: () => ({{ version: "0.1.0" }}),
      }},
      alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
      tabs: {{
        onUpdated: {{
          addListener: (fn) => updateListeners.push(fn),
          removeListener: (fn) => {{ updateListeners = updateListeners.filter((x) => x !== fn); }},
        }},
        onRemoved: {{ addListener: (fn) => {{ removedCb = fn; }} }},
        get: async (id) => ({{ id, url: curUrl, status: "complete" }}),
        create: async (info) => ({{ id: 8, url: curUrl, status: "complete" }}),
        update: async (id, info) => {{
          const t = {{ id, url: curUrl, status: "complete" }};
          updateListeners.slice().forEach((fn) => fn(id, {{ status: "loading" }}, t));
          updateListeners.slice().forEach((fn) => fn(id, {{ status: "complete" }}, t));
        }},
        connect: () => ({{
          onMessage: {{ addListener: () => {{}} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: () => {{}},
          disconnect: () => {{}},
        }}),
      }},
      scripting: {{ executeScript: async () => {{}} }},
      action: {{
        setBadgeText: () => {{}},
        setBadgeBackgroundColor: () => {{}},
        onClicked: {{ addListener: () => {{}} }},
      }},
    }},
  }};
  vm.runInNewContext(bgCode, bgCtx);

  // R23: cold-start removal of auth tab 7 clears persisted authTabId after storage load
  removedCb(7);
  await new Promise((r) => setTimeout(r, 60));
  assert.strictEqual(savedSession.authTabId, null, "R23: cold-start removal must clear authTabId");

  // R05: fresh request landing on /chat/wrongchat is rejected
  curUrl = "https://grok.com/chat/wrongchat";
  await bgMsg({{
    id: "r05", type: "run_turn", site: "grok_web", mode: "default", prompt: "fresh", timeout_s: 5,
  }});
  assert.strictEqual(nativeOut.find((f) => f.id === "r05").status, "site_unavailable");

  // R07: native disconnect finalizes hanging turn and frees site
  curUrl = "https://grok.com/";
  const hanging = bgMsg({{
    id: "r07", type: "run_turn", site: "grok_web", mode: "default", prompt: "hang", timeout_s: 30,
  }});
  await new Promise((r) => setTimeout(r, 40));
  nativeDisc();
  await hanging;
  console.log("R03_TO_R23_OK");
}}
runAsyncChecks().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "R03_TO_R23_OK" in proc.stdout
    quota_line = next(line[6:] for line in proc.stdout.splitlines() if line.startswith("QUOTA:"))
    assert parse_retry_after(quota_line, datetime.now(UTC)) == 7200


def test_b1_b2_b3_l1_l4_regressions_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");

const makeEl = (text, opts = {{}}) => ({{
  innerText: text, offsetWidth: 10, offsetHeight: 10,
  getClientRects: () => [{{}}],
  attrs: opts.attrs || {{}},
  getAttribute(k) {{ return this.attrs[k] ?? null; }},
  closest(sel) {{ return opts.closest?.(sel) || null; }},
  contains(other) {{ return other === this || (opts.children || []).includes(other); }},
  clicked: 0, click() {{ this.clicked++; }},
}});

// B1: visible a[href*="login"] inside assistant message must NOT trigger login_required
const loginLinkInReply = makeEl("https://example.com/login");
const assistantMsg = makeEl("Visit https://example.com/login", {{
  children: [loginLinkInReply],
}});
const composer = makeEl("");
let listeners = 0;
const rtObj = {{ id: "ext-b1", onConnect: {{ addListener: () => {{ listeners++; }} }} }};
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: "Visit https://example.com/login" }},
    querySelector: (sel) => sel === "composer" ? composer : null,
    querySelectorAll: (sel) => {{
      if (sel === "composer") return [composer];
      if (sel === "assistant") return [assistantMsg];
      if (sel.includes("login")) return [loginLinkInReply];
      return [];
    }},
  }},
  chrome: {{ runtime: rtObj }},
  TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, Error, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
assert.strictEqual(listeners, 1);
// Same chrome.runtime -> deduped
vm.runInNewContext(commonCode, ctx);
assert.strictEqual(listeners, 1);
// L1: simulated extension reload gives a new chrome.runtime object with same id -> re-registers
ctx.chrome.runtime = {{ id: "ext-b1", onConnect: {{ addListener: () => {{ listeners++; }} }} }};
vm.runInNewContext(commonCode, ctx);
assert.strictEqual(listeners, 2, "L1: reloaded chrome.runtime must re-register listener");

const common = ctx.window.OneChatWebCommon;
assert.strictEqual(
  common.detectAuthOrChallenge(['a[href*="login"]'], [/log in/i], ["composer"], ["assistant"]),
  null,
  "B1: login link inside assistant transcript must not trigger login_required",
);
// Login link OUTSIDE transcript still triggers login_required
const headerLogin = makeEl("Sign in");
ctx.document.querySelectorAll = (sel) => {{
  if (sel === "composer") return [composer];
  if (sel === "assistant") return [assistantMsg];
  if (sel.includes("login")) return [headerLogin];
  return [];
}};
assert.strictEqual(
  common.detectAuthOrChallenge(['a[href*="login"]'], [/log in/i], ["composer"], ["assistant"]),
  "login_required",
);

// B2: assistant reply identical to submitted prompt ("Hi") must succeed (not time out)
const replyHi = makeEl("Hi");
ctx.document.querySelectorAll = (sel) => (sel === "assistant" ? [replyHi] : []);
const b2Adapter = {{
  authSelectors: [], authPatterns: [], quotaPatterns: [],
  composerSelectors: [], stopButtonSelectors: [],
  assistantMessageSelectors: ["assistant"],
  extractResponse: (el) => el.innerText,
}};

async function runAsync() {{
  const resB2 = await common.waitForTurnCompletion({{
    adapter: b2Adapter, beforeCount: 0, beforeNodes: new Set(),
    beforeIds: new Set(), beforeSignatures: new Set(),
    submittedPrompt: "Hi", timeoutMs: 4500, signal: null,
  }});
  assert.strictEqual(resB2.status, "ok", "B2: identical prompt/reply must succeed");
  assert.strictEqual(resB2.text, "Hi");

  // B3 + L4 in background.js:
  // B3: cancel arriving during tabForSite before navigateAndWait must reject cleanly (no TDZ)
  // L4: chrome-error:// page must return site_unavailable, NOT auth_required
  let bgMsg = null, nativeOut = [], curUrl = "chrome-error://chromewebdata/";
  const bgCtx = {{
    URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout, console,
    chrome: {{
      storage: {{
        session: {{
          get: async () => ({{ managedTabs: {{ grok_web: 5 }}, authTabId: null }}),
          set: async () => {{}},
        }},
      }},
      runtime: {{
        onStartup: {{ addListener: () => {{}} }},
        onInstalled: {{ addListener: () => {{}} }},
        connectNative: () => ({{
          onMessage: {{ addListener: (fn) => {{ bgMsg = fn; }} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: (f) => nativeOut.push(f),
        }}),
        getManifest: () => ({{ version: "0.1.0" }}),
      }},
      alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
      tabs: {{
        onUpdated: {{ addListener: () => {{}}, removeListener: () => {{}} }},
        onRemoved: {{ addListener: () => {{}} }},
        get: async (id) => new Promise((r) => setTimeout(
          () => r({{ id, url: curUrl, status: "complete" }}), 30
        )),
        create: async () => ({{ id: 6, url: curUrl, status: "complete" }}),
        update: async () => {{}},
        connect: () => ({{
          onMessage: {{ addListener: () => {{}} }},
          onDisconnect: {{ addListener: () => {{}} }},
          postMessage: () => {{}},
          disconnect: () => {{}},
        }}),
      }},
      scripting: {{ executeScript: async () => {{}} }},
      action: {{
        setBadgeText: () => {{}},
        setBadgeBackgroundColor: () => {{}},
        onClicked: {{ addListener: () => {{}} }},
      }},
    }},
  }};
  vm.runInNewContext(bgCode, bgCtx);

  // L4: chrome-error:// must be site_unavailable, not auth_required
  await bgMsg({{
    id: "l4", type: "run_turn", site: "grok_web", mode: "default", prompt: "hi", timeout_s: 5,
  }});
  assert.strictEqual(nativeOut.find((f) => f.id === "l4").status, "site_unavailable");

  // B3: cancel while tabForSite is awaiting tabs.get -> no ReferenceError
  curUrl = "https://grok.com/";
  const pB3 = bgMsg({{
    id: "b3", type: "run_turn", site: "grok_web", mode: "default", prompt: "hi", timeout_s: 5,
  }});
  setTimeout(
    () => bgMsg({{ id: "c-b3", type: "cancel_turn", target_id: "b3", site: "grok_web" }}), 5
  );
  await pB3;
  const rB3 = nativeOut.find((f) => f.id === "b3");
  assert.strictEqual(rB3.status, "cancelled");
  assert.ok(!String(rB3.error || "").includes("ReferenceError"), "B3: no TDZ ReferenceError");
  console.log("B1_B2_B3_L1_L4_OK");
}}
runAsync().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "B1_B2_B3_L1_L4_OK" in proc.stdout


def test_b4_windows_private_acl_and_b5_manifest_symlink_rejected(tmp_path: Path, monkeypatch):
    import ctypes

    from onechat.executors._private_fs import apply_windows_private_acl

    # B5: POSIX install_native_host must refuse a symlink at manifest destination (not follow it)
    monkeypatch.setattr("onechat.executors.web_app.installer.sys.platform", "darwin")
    target = tmp_path / "sensitive.txt"
    target.write_text("original", encoding="utf-8")
    manifest_dir = tmp_path / "Library/Application Support/Google/Chrome/NativeMessagingHosts"
    manifest_dir.mkdir(parents=True)
    link = manifest_dir / "com.onechat.web_bridge.json"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="linked native host manifest"):
        install_native_host(
            "a" * 32,
            "chrome",
            home=tmp_path,
            state_dir=tmp_path / "state",
            onechat_bin=["/usr/local/bin/onechat"],
        )
    assert target.read_text(encoding="utf-8") == "original"

    # B4: apply_windows_private_acl builds a protected user+SYSTEM-only DACL and frees handles
    seen: dict[str, object] = {"freed": 0, "closed": 0}

    class _Fn:
        def __init__(self, fn):
            self._fn = fn

        def __call__(self, *args):
            return self._fn(*args)

    class FakeK32:
        GetCurrentProcess = _Fn(lambda: 101)
        CloseHandle = _Fn(lambda _h: seen.__setitem__("closed", seen["closed"] + 1) or 1)
        LocalFree = _Fn(lambda _p: seen.__setitem__("freed", seen["freed"] + 1) or 0)

    class FakeAdv:
        def __init__(self):
            self.OpenProcessToken = _Fn(self._open_token)
            self.GetTokenInformation = _Fn(self._token_info)
            self.ConvertSidToStringSidW = _Fn(self._sid_str)
            self.ConvertStringSecurityDescriptorToSecurityDescriptorW = _Fn(self._sddl)
            self.GetSecurityDescriptorDacl = _Fn(self._get_dacl)
            self.SetNamedSecurityInfoW = _Fn(self._set_sec)

        def _open_token(self, _p, _a, out):
            out._obj.value = 202
            return 1

        def _token_info(self, _t, _cls, buf, size, needed):
            if buf is None:
                needed._obj.value = 16
                return 0
            return 1

        def _sid_str(self, _sid, out):
            out._obj.value = "S-1-5-21-TESTUSER"
            return 1

        def _sddl(self, sddl, _rev, out_sd, _sz):
            seen["sddl"] = sddl
            out_sd._obj.value = 303
            return 1

        def _get_dacl(self, _sd, present, dacl, _defaulted):
            present._obj.value = 1
            dacl._obj.value = 404
            return 1

        def _set_sec(self, path, obj_type, sec_info, _o, _g, _dacl, _sacl):
            seen["sec_info"] = sec_info
            seen["path"] = path
            return 0

    class FakeCtypes:
        WinError = OSError
        POINTER = staticmethod(ctypes.POINTER)
        byref = staticmethod(ctypes.byref)
        create_string_buffer = staticmethod(ctypes.create_string_buffer)
        cast = staticmethod(ctypes.cast)
        get_last_error = staticmethod(lambda: 5)

        @staticmethod
        def WinDLL(name, **_kw):
            return FakeK32() if name == "kernel32" else FakeAdv()

    apply_windows_private_acl(tmp_path / "state", is_dir=True, ctypes_mod=FakeCtypes)
    assert seen["sddl"] == "D:P(A;OICI;FA;;;S-1-5-21-TESTUSER)(A;OICI;FA;;;SY)"
    assert seen["sec_info"] == 0x80000004
    assert seen["closed"] == 1 and seen["freed"] == 2


def test_c4_turnstile_iframe_with_composer_and_tab_closed_during_nav_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const bgCode = fs.readFileSync({str(ext / "background.js")!r}, "utf8");

const makeEl = (text) => ({{
  innerText: text, offsetWidth: 10, offsetHeight: 10,
  getClientRects: () => [{{}}], getAttribute: () => null,
  contains(o) {{ return o === this; }},
}});
const composer = makeEl("");
const visibleCf = makeEl("");
let showComposer = true;
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: "" }},
    querySelector: (sel) => (showComposer && sel === "composer" ? composer : null),
    querySelectorAll: (sel) => {{
      if (sel === "composer") return showComposer ? [composer] : [];
      if (sel.includes("cloudflare")) return [visibleCf];
      return [];
    }},
  }},
  chrome: {{ runtime: {{ id: "c4-test", onConnect: {{ addListener: () => {{}} }} }} }},
  TextEncoder, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
const common = ctx.window.OneChatWebCommon;

// C4: pre-mounted Turnstile iframe while composer is visible must NOT trigger cloudflare_challenge
assert.strictEqual(common.detectAuthOrChallenge([], [], ["composer"], []), null);
// Without composer (true interstitial), visible Turnstile iframe MUST trigger cloudflare_challenge
showComposer = false;
assert.strictEqual(common.detectAuthOrChallenge([], [], ["composer"], []), "cloudflare_challenge");

// Tab closed during navigation must report site_unavailable (consistent with port phase)
let bgMsg = null, removedCb = null, nativeOut = [];
const bgCtx = {{
  URL, Set, Map, Object, Math, Date, Promise, Error, setTimeout, clearTimeout, console,
  chrome: {{
    storage: {{
      session: {{
        get: async () => ({{ managedTabs: {{ grok_web: 9 }}, authTabId: null }}),
        set: async () => {{}},
      }},
    }},
    runtime: {{
      onStartup: {{ addListener: () => {{}} }},
      onInstalled: {{ addListener: () => {{}} }},
      connectNative: () => ({{
        onMessage: {{ addListener: (fn) => {{ bgMsg = fn; }} }},
        onDisconnect: {{ addListener: () => {{}} }},
        postMessage: (f) => nativeOut.push(f),
      }}),
      getManifest: () => ({{ version: "0.1.0" }}),
    }},
    alarms: {{ create: () => {{}}, onAlarm: {{ addListener: () => {{}} }} }},
    tabs: {{
      onUpdated: {{ addListener: () => {{}}, removeListener: () => {{}} }},
      onRemoved: {{ addListener: (fn) => {{ removedCb = fn; }} }},
      get: async (id) => ({{ id, url: "https://grok.com/", status: "loading" }}),
      create: async () => ({{ id: 9, url: "https://grok.com/", status: "loading" }}),
      update: async () => {{}},
      connect: () => ({{
        onMessage: {{ addListener: () => {{}} }},
        onDisconnect: {{ addListener: () => {{}} }},
        postMessage: () => {{}},
        disconnect: () => {{}},
      }}),
    }},
    scripting: {{ executeScript: async () => {{}} }},
    action: {{
      setBadgeText: () => {{}},
      setBadgeBackgroundColor: () => {{}},
      onClicked: {{ addListener: () => {{}} }},
    }},
  }},
}};
vm.runInNewContext(bgCode, bgCtx);
const pNav = bgMsg({{
  id: "tab-close-nav", type: "run_turn", site: "grok_web", mode: "default", prompt: "hi",
  timeout_s: 10,
}});
setTimeout(() => removedCb(9), 25);
pNav.then(() => {{
  const res = nativeOut.find((f) => f.id === "tab-close-nav");
  assert.strictEqual(res.status, "site_unavailable");
  console.log("C4_AND_TAB_CLOSE_OK");
}}).catch((e) => {{ console.error(e); process.exit(1); }});
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "C4_AND_TAB_CLOSE_OK" in proc.stdout


def test_deepseek_bodytext_rerender_and_grok_sources_dedup_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const deepseekCode = fs.readFileSync({str(ext / "content/adapters/deepseek.js")!r}, "utf8");
const grokCode = fs.readFileSync({str(ext / "content/adapters/grok.js")!r}, "utf8");

let bodyText = "Here is how to sign in or log in to an OAuth app.";
let dialogs = [];
const ctx = {{
  window: null,
  Node: {{ TEXT_NODE: 3, ELEMENT_NODE: 1 }},
  document: {{
    body: {{ get innerText() {{ return bodyText; }} }},
    querySelector: () => null,
    querySelectorAll: (sel) => (sel.includes('role="dialog"') ? dialogs : []),
  }},
  chrome: {{ runtime: {{ id: "ext-p21", onConnect: {{ addListener: () => {{}} }} }} }},
  TextEncoder, URL, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
vm.runInNewContext(deepseekCode, ctx);
vm.runInNewContext(grokCode, ctx);
const common = ctx.window.OneChatWebCommon;
const ds = ctx.window.OneChatSiteAdapters["deepseek_web"];
const gr = ctx.window.OneChatSiteAdapters["grok_web"];

// Transient re-render: no composer, no transcript, body mentions "sign in" -> NOT login_required
assert.strictEqual(
  common.detectAuthOrChallenge(
    ds.authSelectors, ds.authPatterns, ds.composerSelectors, ds.assistantMessageSelectors
  ),
  null,
  "casual 'sign in' mention in bodyText must not trigger login_required"
);
// Explicit full-page DeepSeek login wall STILL triggers login_required
bodyText = "Welcome! Sign in to DeepSeek to continue.";
assert.strictEqual(
  common.detectAuthOrChallenge(
    ds.authSelectors, ds.authPatterns, ds.composerSelectors, ds.assistantMessageSelectors
  ),
  "login_required",
);
// Explicit auth dialog STILL triggers login_required
bodyText = "normal page";
dialogs = [{{
  innerText: "Log in to DeepSeek",
  offsetWidth: 10, offsetHeight: 10, getClientRects: () => [{{}}],
  contains(o) {{ return o === this; }},
}}];
assert.strictEqual(
  common.detectAuthOrChallenge(
    ds.authSelectors, ds.authPatterns, ds.composerSelectors, ds.assistantMessageSelectors
  ),
  "login_required",
);

// grok.js: URL already in markdown body is not duplicated in ### Sources, new URL is kept
const inlineLink = {{
  nodeType: 1, tagName: "A", href: "https://x.com/user/status/1",
  innerText: "Post 1", childNodes: [{{ nodeType: 3, nodeValue: "Post   1" }}],
}};
const extraLink = {{
  href: "https://x.com/user/status/2",
  innerText: "Citation 2",
}};
const root = {{
  nodeType: 1, tagName: "DIV",
  childNodes: [{{ nodeType: 3, nodeValue: "See " }}, inlineLink],
  querySelectorAll: () => [inlineLink, extraLink],
}};
const md = gr.extractResponse(root);
assert.strictEqual((md.match(/status\\/1/g) || []).length, 1, "inline URL must not duplicate");
assert.ok(md.includes("### Sources") && md.includes("status/2"));
console.log("P21_AND_GROK_DEDUP_OK");
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "P21_AND_GROK_DEDUP_OK" in proc.stdout


def test_live_2026_dom_calibration_selectors_and_cloudflare_via_node():
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    ext = Path(__file__).parents[1] / "src/onechat/executors/web_app/extension"
    script = f"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");
const commonCode = fs.readFileSync({str(ext / "content/common.js")!r}, "utf8");
const grokCode = fs.readFileSync({str(ext / "content/adapters/grok.js")!r}, "utf8");
const chatgptCode = fs.readFileSync({str(ext / "content/adapters/chatgpt.js")!r}, "utf8");
const ctx = {{
  window: null,
  document: {{
    body: {{ innerText: "Verifying you are human. This may take a few seconds." }},
    querySelector: () => null,
    querySelectorAll: () => [],
  }},
  chrome: {{ runtime: {{ id: "ext-live-2026", onConnect: {{ addListener: () => {{}} }} }} }},
  TextEncoder, URL, RegExp, Array, Math, JSON, Date, Set, Promise, setTimeout, clearTimeout,
}};
ctx.window = ctx;
vm.runInNewContext(commonCode, ctx);
vm.runInNewContext(grokCode, ctx);
vm.runInNewContext(chatgptCode, ctx);
const common = ctx.window.OneChatWebCommon;
const grok = ctx.window.OneChatSiteAdapters["grok_web"];
const chatgpt = ctx.window.OneChatSiteAdapters["chatgpt_web"];

assert.strictEqual(
  common.detectAuthOrChallenge(grok.authSelectors, grok.authPatterns, grok.composerSelectors, []),
  "cloudflare_challenge",
);
assert.ok(chatgpt.assistantMessageSelectors.includes("[data-response-body]"));
assert.ok(grok.assistantMessageSelectors.includes('[data-testid="assistant-message"]'));
assert.ok(!grok.assistantMessageSelectors.includes('[data-testid*="response"]'));
assert.ok(!grok.assistantMessageSelectors.includes('[data-testid*="assistant"]'));
console.log("LIVE_2026_CALIBRATION_OK");
"""
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, check=True)
    assert "LIVE_2026_CALIBRATION_OK" in proc.stdout
