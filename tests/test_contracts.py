"""Plan 02 contract tests: ExecutorSpec validation, tier ordering, TurnResult shape."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from onechat.contracts import (
    Capability,
    CostClass,
    ExecutorSpec,
    Stop,
    Tier,
    TurnResult,
)


def cli_spec(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "codex-main",
        "kind": "cli",
        "profile": "codex",
        "model": "gpt-5-codex",
        "tier": Tier.MEDIUM,
        "capabilities": frozenset({Capability.CHAT, Capability.CODE}),
        "cost": CostClass.SUBSCRIPTION,
        "family": "openai",
    }
    base.update(overrides)
    return base


def api_spec(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "groq-fast",
        "kind": "api",
        "model": "llama-3.1-8b-instant",
        "tier": Tier.LOW,
        "capabilities": frozenset({Capability.CHAT}),
        "cost": CostClass.FREE,
        "family": "meta",
        "base_url": "https://api.groq.com/openai/v1",
        "api_key_env": "GROQ_API_KEY",
    }
    base.update(overrides)
    return base


def test_cli_spec_requires_profile() -> None:
    with pytest.raises(ValidationError, match="profile"):
        ExecutorSpec(**{k: v for k, v in cli_spec().items() if k != "profile"})


def test_api_spec_requires_base_url_and_key_env() -> None:
    with pytest.raises(ValidationError, match="base_url"):
        ExecutorSpec(**{k: v for k, v in api_spec().items() if k != "base_url"})
    with pytest.raises(ValidationError, match="api_key_env"):
        ExecutorSpec(**{k: v for k, v in api_spec().items() if k != "api_key_env"})


def test_api_spec_cannot_claim_code() -> None:
    with pytest.raises(ValidationError, match="CHAT"):
        ExecutorSpec(**api_spec(capabilities=frozenset({Capability.CHAT, Capability.CODE})))


def test_tier_ordering() -> None:
    assert Tier.LOW < Tier.MEDIUM < Tier.HIGH < Tier.MAX


def test_stop_values_are_stable() -> None:
    assert {s.value for s in Stop} == {"done", "quota", "auth", "error", "timeout"}


def test_turn_result_defaults_never_raise() -> None:
    result = TurnResult(stop=Stop.DONE)
    assert result.text == "" and result.usage.input_tokens == 0
    assert result.native_session_id is None and result.duration_s == 0.0


def test_env_tilde_placeholder_documented() -> None:
    """ExecutorSpec.env values may contain '~' (expanded at run time, not at parse)."""
    spec = ExecutorSpec(**cli_spec(id="codex-acc2", env={"CODEX_HOME": "~/.asf/accounts/codex"}))
    assert spec.env["CODEX_HOME"] == "~/.asf/accounts/codex"
    assert isinstance(spec.model, str) and isinstance(Path, type)


def test_api_spec_requires_chat_capability() -> None:
    # Plan 02 §2: api capabilities == {CHAT} exactly — an empty set is rejected.
    with pytest.raises(ValidationError, match="CHAT"):
        ExecutorSpec(**api_spec(capabilities=frozenset()))


def test_skill_gates_are_normalized_and_invalid_types_fail_loudly() -> None:
    spec = ExecutorSpec(**cli_spec(only_skills=[" PHP ", "WordPress"], exclude_skills="SQL, py"))
    assert spec.only_skills == frozenset({"php", "wordpress"})
    assert spec.exclude_skills == frozenset({"sql", "py"})

    # A malformed mapping must not silently disable a hard gate (fail-open).
    with pytest.raises(ValidationError, match="only_skills"):
        ExecutorSpec(**cli_spec(only_skills={"php": True}))
    with pytest.raises(ValidationError, match="only_skills"):
        ExecutorSpec(**cli_spec(only_skills=None))
    with pytest.raises(ValidationError, match="only_skills"):
        ExecutorSpec(**cli_spec(only_skills="   "))
    # H-09: a non-empty list of blanks must not silently become an unrestricted gate.
    with pytest.raises(ValidationError, match="only_skills"):
        ExecutorSpec(**cli_spec(only_skills=["", "  "]))
    with pytest.raises(ValidationError, match="exclude_skills"):
        ExecutorSpec(**cli_spec(exclude_skills=[" "]))


def test_unknown_executor_fields_are_rejected() -> None:
    with pytest.raises(ValidationError, match="only_skill"):
        ExecutorSpec(**cli_spec(only_skill=["php"]))


def test_api_executor_rejects_reasoning_effort() -> None:
    with pytest.raises(ValidationError, match="reasoning_effort"):
        ExecutorSpec(**api_spec(reasoning_effort="high"))


def test_spend_summary_model_and_usage_cost_fields() -> None:
    import onechat
    from onechat.contracts import SpendSummary, Usage

    assert onechat.SpendSummary is SpendSummary
    s = SpendSummary()
    assert s.total_usd == 0.0 and s.unpriced_calls == 0
    u = Usage(cost_status="reported", provider_record_id="r-1")
    assert u.cost_status == "reported" and u.provider_record_id == "r-1"


def test_is_same_model_rules() -> None:
    from onechat.model_match import is_same_model

    assert is_same_model("claude-sonnet-4-5", "claude-sonnet-4-5-20250929") is True
    assert is_same_model("anthropic/claude-sonnet-4-5", "claude-sonnet-4-5") is True
    assert is_same_model("gemini-2.5-pro", "gemini-2.5-flash") is False
    assert is_same_model("qwen-30b", "qwen-7b") is False
    assert is_same_model("gpt-5", "gpt-5-mini") is False


def test_sanitize_served_model_rejects_control_chars_placeholders_and_long() -> None:
    from onechat.model_match import sanitize_served_model

    for bad in ("\n", "unknown", "a" * 257, "", None, 123, "x\x07y"):
        assert sanitize_served_model(bad) is None
    assert sanitize_served_model("  claude-x-1 ") == "claude-x-1"
