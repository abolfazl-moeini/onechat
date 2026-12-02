from __future__ import annotations

from pathlib import Path

from onechat.config import CliProfile, RouterConfig, TierPolicy
from onechat.contracts import Capability, CostClass, ExecutorSpec, Tier
from onechat.router_helpers import eligible_specs, select_candidates
from onechat.scoring import SkillRoutingConfig
from onechat.selector import Need, order_candidates, resolve_tier


def _spec(
    id: str,
    model: str = "m",
    only_skills: list[str] | None = None,
    exclude_skills: list[str] | None = None,
    scores: dict[str, float] | None = None,
    priority: int = 10,
) -> ExecutorSpec:
    return ExecutorSpec(
        id=id,
        kind="cli",
        profile="opencode",
        capabilities=frozenset({Capability.CHAT, Capability.CODE}),
        tier=Tier.HIGH,
        cost=CostClass.SUBSCRIPTION,
        family="opencode",
        model=model,
        only_skills=frozenset(only_skills or ()),
        exclude_skills=frozenset(exclude_skills or ()),
        scores=scores or {},
        priority=priority,
    )


def test_only_skills_blocks_empty_and_unrelated_skills_even_when_others_down() -> None:
    nemotron = _spec(
        "nemotron-ultra",
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
        only_skills=["php", "wordpress", "sql", "rs", "architecture"],
        scores={"php": 95.0, "wordpress": 95.0, "sql": 95.0, "rs": 95.0, "architecture": 95.0},
        priority=5,
    )
    general = _spec("codex-main", "gpt-6-luna", priority=10)
    specs = [nemotron, general]
    cfg = SkillRoutingConfig()
    policy = TierPolicy()

    # Empty skills (general prompt): nemotron MUST NOT be selected
    cands_empty = order_candidates(
        Need(capability=Capability.CODE, skills=()),
        Tier.MEDIUM,
        specs,
        usable=lambda s: s.id != "codex-main",  # even when general is down!
        policy=policy,
        skill_cfg=cfg,
    )
    assert cands_empty == []

    # Unrelated skill (python): nemotron MUST NOT be selected
    cands_py = order_candidates(
        Need(capability=Capability.CODE, skills=("py",)),
        Tier.MEDIUM,
        specs,
        usable=lambda s: s.id != "codex-main",
        policy=policy,
        skill_cfg=cfg,
    )
    assert cands_py == []

    # Matching skill (wordpress): nemotron IS selected first
    cands_wp = order_candidates(
        Need(capability=Capability.CODE, skills=("wordpress",)),
        Tier.MEDIUM,
        specs,
        usable=lambda _: True,
        policy=policy,
        skill_cfg=cfg,
    )
    assert [s.id for s in cands_wp] == ["nemotron-ultra", "codex-main"]


def test_exclude_skills_overrides_only_skills_on_mixed_prompts() -> None:
    nemotron = _spec(
        "nemotron-ultra",
        only_skills=["sql", "php"],
        exclude_skills=["py"],
    )
    ordered = order_candidates(
        Need(capability=Capability.CODE, skills=("py", "sql")),
        Tier.MEDIUM,
        [nemotron],
        usable=lambda _: True,
        policy=TierPolicy(),
        skill_cfg=SkillRoutingConfig(),
    )
    assert ordered == []


def test_eligible_specs_respects_only_and_exclude_skills(tmp_path: Path) -> None:
    nemotron = _spec("nemotron-ultra", only_skills=["php", "sql"])
    general = _spec("codex-main")
    prof = CliProfile(
        name="opencode",
        binary="opencode",
        new=["{prompt}"],
        resume=["{prompt}"],
        parser="plain",
    )
    rcfg = RouterConfig(
        db_path=tmp_path / "r.db", executors=[nemotron, general], profiles={"opencode": prof}
    )
    # Without matching skills, nemotron is NOT eligible
    el_py = eligible_specs(Need(capability=Capability.CODE, skills=("py",)), rcfg.executors, rcfg)
    assert [s.id for s in el_py] == ["codex-main"]
    # With matching skill, nemotron IS eligible
    el_php = eligible_specs(Need(capability=Capability.CODE, skills=("php",)), rcfg.executors, rcfg)
    assert [s.id for s in el_php] == ["nemotron-ultra", "codex-main"]


def test_pinned_executor_bypasses_only_skills() -> None:
    nemotron = _spec("nemotron-ultra", only_skills=["php"])
    ordered = order_candidates(
        Need(capability=Capability.CODE, executor_id="nemotron-ultra", skills=("py",)),
        Tier.MEDIUM,
        [nemotron],
        usable=lambda _: True,
        policy=TierPolicy(),
        skill_cfg=SkillRoutingConfig(),
    )
    assert [s.id for s in ordered] == ["nemotron-ultra"]


def test_eligible_specs_keeps_pinned_executor_with_mismatched_skills(tmp_path: Path) -> None:
    nemotron = _spec("nemotron-ultra", only_skills=["php"])
    general = _spec("codex-main")
    prof = CliProfile(
        name="opencode",
        binary="opencode",
        new=["{prompt}"],
        resume=["{prompt}"],
        parser="plain",
    )
    rcfg = RouterConfig(
        db_path=tmp_path / "r.db", executors=[nemotron, general], profiles={"opencode": prof}
    )
    eligible = eligible_specs(
        Need(capability=Capability.CODE, executor_id="nemotron-ultra", skills=("py",)),
        rcfg.executors,
        rcfg,
    )
    assert [s.id for s in eligible] == ["nemotron-ultra", "codex-main"]


def test_eligible_specs_matches_strict_role_and_model_routing(tmp_path: Path) -> None:
    """M-26: retry_at hints must not advertise executors runtime routing forbids."""
    a = _spec("a", model="model-a")
    b = _spec("b", model="model-b")
    prof = CliProfile(
        name="opencode",
        binary="opencode",
        new=["{prompt}"],
        resume=["{prompt}"],
        parser="plain",
    )
    rcfg = RouterConfig(
        db_path=tmp_path / "r.db",
        executors=[a, b],
        profiles={"opencode": prof},
        roles={"builder": "a"},
    )

    by_role = eligible_specs(
        Need(capability=Capability.CODE, role="builder", allow_fallback=False),
        rcfg.executors,
        rcfg,
    )
    assert [s.id for s in by_role] == ["a"]

    by_model = eligible_specs(
        Need(capability=Capability.CODE, model="model-b", allow_fallback=False),
        rcfg.executors,
        rcfg,
    )
    assert [s.id for s in by_model] == ["b"]


def test_select_candidates_returns_effective_need_with_auto_detected_skills(
    tmp_path: Path,
) -> None:
    nemotron = _spec("nemotron-ultra", model="nemotron", only_skills=["php"], priority=5)
    general = _spec("codex-main", model="gpt-6-luna", priority=10)
    prof = CliProfile(
        name="opencode",
        binary="opencode",
        new=["{prompt}"],
        resume=["{prompt}"],
        parser="plain",
    )
    rcfg = RouterConfig(
        db_path=tmp_path / "r.db", executors=[nemotron, general], profiles={"opencode": prof}
    )
    cands, eligible, _, eff_need = select_candidates(
        Need(capability=Capability.CODE),
        "Fix src/Plugin.php",
        Tier.MEDIUM,
        rcfg.executors,
        {},
        rcfg,
        lambda _: True,
        workdir=tmp_path,
    )
    assert eff_need.skills == ("php",)
    assert [s.id for s in cands] == ["nemotron-ultra", "codex-main"]
    assert [s.id for s in eligible] == ["nemotron-ultra", "codex-main"]


def test_resolve_tier_max_keywords_and_high_keywords_override_by_task_kind() -> None:
    policy = TierPolicy(
        by_task_kind={"review": Tier.HIGH, "code": Tier.MEDIUM},
        high_keywords=["security", "architecture"],
        max_keywords=["lock-free", "algorithm"],
        min_tier=Tier.MEDIUM,
        max_tier=Tier.MAX,
    )
    assert resolve_tier(Need(task_kind="review"), "Review normal handler", policy) == Tier.HIGH
    assert (
        resolve_tier(Need(task_kind="review"), "Review lock-free ring buffer", policy) == Tier.MAX
    )
    assert resolve_tier(Need(task_kind="code"), "Fix security bug", policy) == Tier.HIGH


def test_tier_keywords_are_case_insensitive_and_accept_comma_strings() -> None:
    policy = TierPolicy(
        high_keywords="Security, ARCHITECTURE",
        max_keywords="Lock-Free",
        min_tier=Tier.MEDIUM,
        max_tier=Tier.MAX,
    )
    assert policy.high_keywords == ["security", "architecture"]
    assert policy.max_keywords == ["lock-free"]
    assert (
        resolve_tier(Need(task_kind="review"), "Review LOCK-FREE ring buffer", policy) == Tier.MAX
    )
