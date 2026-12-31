"""Config loading (Plan 02 §3-4): defaults.yaml + user overrides, CLI profile registry.

User config resolution (T03): explicit user_path wins; else $ASF_CONFIG; else
~/.asf/config.yaml when present. Nested sections (tier_policy/handoff/cooldown) deep-merge;
scalar keys: user wins; executors merge by id.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from yaml.constructor import ConstructorError

from .contracts import Capability, CostClass, ExecutorSpec, Tier
from .scoring import SkillRoutingConfig

_PACKAGE_DIR = Path(__file__).resolve().parent
_ENV_FILE_OWNED: dict[str, str] = {}

# M-35: one in-code source of truth, mirrored by defaults.yaml (parity is tested).
DEFAULT_ROLES: dict[str, str] = {
    "builder": "codex",
    "reviewer": "claude",
    "auditor": "codex",
}


class CliProfile(BaseModel):
    """How to drive one CLI family headlessly (template rules in Plan 02 §4)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    binary: str
    new: list[str]
    resume: list[str]
    auto: list[str] = Field(default_factory=list)
    unsafe_auto: list[str] = Field(default_factory=list)
    prompt_via: Literal["argv", "stdin"] = "argv"
    large_prompt_via_stdin: bool = False
    prompt_separator: bool = True
    parser: str
    quota_patterns: list[str] = Field(default_factory=list)
    auth_patterns: list[str] = Field(default_factory=list)
    unavailable_patterns: list[str] = Field(default_factory=list)
    share_cooldown: bool = False


class HandoffConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recent_turns: int = Field(default=6, ge=0)
    turn_max_chars: int = Field(default=4000, ge=1)
    brief_max_chars: int = Field(default=24000, ge=500)
    compact_threshold_chars: int = Field(default=30000, ge=1)


class TierPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    by_task_kind: dict[str, Tier] = Field(
        default_factory=lambda: {
            "summarize": Tier.LOW,
            "research": Tier.LOW,
            "digest": Tier.MEDIUM,
            "fix": Tier.MEDIUM,
            "test": Tier.MEDIUM,
            "code": Tier.MEDIUM,
            "plan": Tier.HIGH,
            "spec": Tier.HIGH,
            "review": Tier.HIGH,
        }
    )
    chat_default: Tier = Tier.MEDIUM
    high_keywords: list[str] = Field(
        default_factory=lambda: [
            "architecture",
            "design",
            "security",
            "race condition",
            "migration",
            "root cause",
        ]
    )
    max_keywords: list[str] = Field(default_factory=list)
    escalate_every: int = 2
    cost_order: list[CostClass] = Field(
        default_factory=lambda: [CostClass.FREE, CostClass.SUBSCRIPTION, CostClass.PAID]
    )
    allow_paid: bool = False
    min_tier: Tier = Tier.LOW
    max_tier: Tier = Tier.MAX

    @field_validator("high_keywords", "max_keywords", mode="before")
    @classmethod
    def _normalize_keywords(cls, v: object) -> list[str]:
        """Match prompts case-insensitively and accept comma-separated config strings."""
        if v is None:
            return []
        if isinstance(v, str):
            return [item.strip().lower() for item in v.split(",") if item.strip()]
        if isinstance(v, (list, tuple, set, frozenset)):
            return [str(item).strip().lower() for item in v if str(item).strip()]
        raise ValueError("high_keywords/max_keywords must be a list or comma-separated string")

    @field_validator("by_task_kind", mode="before")
    @classmethod
    def _normalize_task_kind_keys(cls, v: object) -> dict[str, Tier]:
        """M-38: task kinds arrive lower-cased from Need; keep config keys in the same form."""
        if v is None:
            return {}
        if not isinstance(v, dict):
            raise ValueError("by_task_kind must be a mapping of task kind to tier")
        normalized: dict[str, Tier] = {}
        for key, value in v.items():
            text = str(key).strip().lower()
            if text:
                normalized[text] = Tier(value) if not isinstance(value, Tier) else value
        return normalized

    @model_validator(mode="after")
    def _validate_tier_bounds(self) -> TierPolicy:
        if self.min_tier > self.max_tier:
            raise ValueError("min_tier must be <= max_tier")
        return self


class CooldownPolicy(BaseModel):
    """Cooldown policy: immediate multi-hour failure caching + optional K1 rate gate."""

    model_config = ConfigDict(extra="forbid")

    min_requests: int = Field(default=1, ge=1)
    failure_rate: float = Field(default=0.5, ge=0.0, le=1.0)
    window_s: int = Field(default=60, ge=1)
    quota_cooldown_s: int = Field(default=7200, ge=0)
    timeout_cooldown_s: int = Field(default=7200, ge=0)
    error_cooldown_s: int = Field(default=14400, ge=0)
    auth_cooldown_s: int = Field(default=86400, ge=0)
    proxy_auth_cooldown_s: int = Field(default=300, ge=0)
    backoff_strikes: list[int] = Field(default_factory=lambda: [7200, 14400, 28800, 86400])
    share_profile_cooldown: bool = True


class BenchmarkTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    executor_id: str
    model: str
    promoted_priority: int = 0


class BenchmarkConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    enabled: bool = False  # M-35: shipped defaults.yaml disables the watchdog
    endpoint: str = "http://127.0.0.1:8789"
    interval_s: int = Field(default=1800, ge=1)
    max_latency_s: float = Field(default=15.0, gt=0)
    timeout_s: float = Field(default=20.0, gt=0)
    promote_roles: list[str] = Field(default_factory=lambda: ["builder", "code"])
    selection_mode: Literal["order", "fastest"] = "order"
    targets: list[BenchmarkTarget] = Field(default_factory=list)


class BatchingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    artifact_dir: str = "~/.onechat/batches"
    base_poll_s: float = Field(default=15.0, gt=0)
    max_poll_s: float = Field(default=300.0, gt=0)
    lease_ttl_s: float = Field(default=300.0, gt=0)
    default_retry_budget: int = Field(default=2, ge=0)


class RouterConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    db_path: Path
    executors: list[ExecutorSpec] = Field(default_factory=list)
    profiles: dict[str, CliProfile] = Field(default_factory=dict)
    handoff: HandoffConfig = Field(default_factory=HandoffConfig)
    tier_policy: TierPolicy = Field(default_factory=TierPolicy)
    cooldown: CooldownPolicy = Field(default_factory=CooldownPolicy)
    benchmark: BenchmarkConfig = Field(default_factory=BenchmarkConfig)
    batching: BatchingConfig = Field(default_factory=BatchingConfig)
    skill_routing: SkillRoutingConfig = Field(default_factory=SkillRoutingConfig)
    model_scores: dict[str, dict[str, float]] = Field(default_factory=dict)
    roles: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_ROLES))
    turn_timeout_s: int = Field(default=600, ge=1)
    inactivity_timeout_s: int = Field(default=180, ge=0)

    @model_validator(mode="after")
    def _profiles_must_exist(self) -> RouterConfig:
        for spec in self.executors:
            if spec.kind == "cli" and spec.profile not in self.profiles:
                raise ValueError(
                    f"executor {spec.id!r} references unknown profile {spec.profile!r}"
                )
        return self


class UniqueKeySafeLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in seen
                seen.add(key)
            except TypeError as exc:
                raise ConstructorError(
                    None, None, "unhashable mapping key", key_node.start_mark
                ) from exc
            if duplicate:
                raise ConstructorError(None, None, f"duplicate key {key!r}", key_node.start_mark)
        return super().construct_mapping(node, deep=deep)


def _read_yaml(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        data = yaml.load(fh, Loader=UniqueKeySafeLoader)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping")
    return data


def _section(data: dict, key: str, source: Path) -> dict:
    """Return a mapping section; reject malformed non-mapping values instead of dropping them."""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{source}: {key} must be a mapping")
    return value


def _executor_rows(data: dict, key: str, source: Path) -> list[dict]:
    value = data.get(key, [])
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError(f"{source}: {key} must be a list of mappings")
    return value


def _deep_merge(base: dict, override: dict) -> dict:
    """Nested dicts merge recursively; scalars and lists: override wins (T03)."""
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _load_package_profiles() -> dict[str, CliProfile]:
    profiles: dict[str, CliProfile] = {}
    for path in sorted((_PACKAGE_DIR / "profiles").glob("*.yaml")):
        profile = CliProfile(**_read_yaml(path))
        profiles[profile.name] = profile
    return profiles


def _validate_parsers(profiles: dict[str, CliProfile]) -> None:
    from .executors.parsers import PARSERS  # deferred: executors import config back

    for profile in profiles.values():
        if profile.parser not in PARSERS:
            raise ValueError(
                f"profile {profile.name!r}: unknown parser {profile.parser!r} "
                f"(known: {sorted(PARSERS)})"
            )


def _merge_executors(defaults: list[ExecutorSpec], user: list[ExecutorSpec]) -> list[ExecutorSpec]:
    user_by_id = {spec.id: spec for spec in user}
    merged = [user_by_id.get(spec.id, spec) for spec in defaults]
    seen = {spec.id for spec in defaults}
    merged += [spec for spec in user if spec.id not in seen]
    return merged


def _reject_duplicate_ids(specs: list[ExecutorSpec], source: Path) -> None:
    seen: set[str] = set()
    for spec in specs:
        if spec.id in seen:
            raise ValueError(f"duplicate executor id {spec.id!r} in {source}")
        seen.add(spec.id)


def _expand_tilde(value: str, home: Path) -> str:
    """Expand only a LEADING ~ (T03): 'HEAD~1' is data, '~/acc' is a home path."""
    if value == "~":
        return str(home)
    if value.startswith("~/"):
        return str(home) + value[1:]
    return value


def _int_setting(data: dict, key: str, default: int, minimum: int) -> int:
    """M-37: timeouts are whole seconds — reject fractional/nonfinite/out-of-range typos."""
    raw = data.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(f"{key} must be a number, got {type(raw).__name__}")
    try:
        number = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number, got {raw!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{key} must be finite, got {raw!r}")
    if number != int(number):
        raise ValueError(f"{key} must be a whole number of seconds, got {raw!r}")
    if int(number) < minimum:
        raise ValueError(f"{key} must be >= {minimum}, got {raw!r}")
    return int(number)


def _expand_env(spec: ExecutorSpec, home: Path) -> ExecutorSpec:
    data = spec.model_dump()
    data["env"] = {k: _expand_tilde(v, home) for k, v in spec.env.items()}
    if spec.desktop_state_dir is not None:
        data["desktop_state_dir"] = _expand_tilde(spec.desktop_state_dir, home)
    if spec.web_state_dir is not None:
        data["web_state_dir"] = _expand_tilde(spec.web_state_dir, home)
    data["capabilities"] = sorted(c.value for c in spec.capabilities)
    return ExecutorSpec(**data)


def _build_specs(raw: list[dict], home: Path) -> list[ExecutorSpec]:
    specs = [
        ExecutorSpec(
            **{
                **spec,
                "tier": Tier(spec["tier"]),
                "cost": CostClass(spec["cost"]),
                "capabilities": frozenset(Capability(c) for c in spec.get("capabilities", [])),
            }
        )
        for spec in raw
    ]
    return [_expand_env(spec, home) for spec in specs]


def _user_config_path(user_path: Path | None, home: Path) -> Path | None:
    """Explicit path wins; else $ONECHAT_CONFIG; else $ASF_CONFIG; else config.yaml."""
    if user_path is not None:
        return user_path
    for env_var in ("ONECHAT_CONFIG", "ASF_CONFIG"):
        env = os.environ.get(env_var)
        if env:
            return Path(env)
    for folder in (".onechat", ".asf"):
        default = home / folder / "config.yaml"
        if default.exists():
            return default
    return None


def _strip_inline_comment(line: str) -> str:
    quote: str | None = None
    for idx, char in enumerate(line):
        if char in "'\"":
            if quote == char:
                quote = None
            elif quote is None:
                quote = char
        elif char == "#" and quote is None and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    import re

    for line in path.read_text(encoding="utf-8").splitlines():
        line = _strip_inline_comment(line.strip())
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        match = re.match(r"^([A-Za-z_0-9]+)=(.*)$", line)
        if match:
            k, v = match.group(1), match.group(2).strip("\"'")
            owned = _ENV_FILE_OWNED.get(k)
            if k not in os.environ or os.environ[k] == owned:
                os.environ[k] = v
                _ENV_FILE_OWNED[k] = v


def _load_all_profiles(home: Path) -> dict[str, CliProfile]:
    profiles = _load_package_profiles()
    for folder in (".asf", ".onechat"):
        for path in sorted((home / folder / "profiles").glob("*.yaml")):
            profile = CliProfile(**_read_yaml(path))
            profiles[profile.name] = profile
    _validate_parsers(profiles)
    return profiles


def load_config(
    user_path: Path | None = None, home: Path | None = None, defaults_path: Path | None = None
) -> RouterConfig:
    """Merge package defaults.yaml with user config; user executors win by id."""
    home = home or Path.home()
    for folder in (".onechat", ".asf"):
        _load_env_file(home / folder / "env")
    defaults_file = defaults_path or (_PACKAGE_DIR / "defaults.yaml")
    defaults_data = _read_yaml(defaults_file)
    user_file = _user_config_path(user_path, home)
    user_source = user_file or Path("<auto>")
    user_data: dict = _read_yaml(user_file) if user_file is not None else {}
    data = _deep_merge(defaults_data, user_data)
    if (
        "db_path" not in user_data
        and (home / ".asf" / "asf.db").exists()
        and not (home / ".onechat" / "onechat.db").exists()
    ):
        data["db_path"] = "~/.asf/asf.db"
    data["db_path"] = _expand_tilde(str(data.get("db_path", "~/.onechat/onechat.db")), home)
    default_specs = _build_specs(_executor_rows(defaults_data, "executors", defaults_file), home)
    _reject_duplicate_ids(default_specs, defaults_file)
    if "executors" in user_data:  # Plan 02 §3: executors merge by id, not replace
        user_specs = _build_specs(_executor_rows(user_data, "executors", user_source), home)
        _reject_duplicate_ids(user_specs, user_source)
        executors = _merge_executors(default_specs, user_specs)
    else:
        executors = default_specs
    return RouterConfig(
        db_path=Path(data["db_path"]),
        executors=executors,
        profiles=_load_all_profiles(home),
        handoff=HandoffConfig(**_section(data, "handoff", user_source)),
        tier_policy=TierPolicy(**_section(data, "tier_policy", user_source)),
        cooldown=CooldownPolicy(**_section(data, "cooldown", user_source)),
        benchmark=BenchmarkConfig(**_section(data, "benchmark", user_source)),
        batching=BatchingConfig(**_section(data, "batching", user_source)),
        skill_routing=SkillRoutingConfig(**_section(data, "skill_routing", user_source)),
        model_scores=dict(_section(data, "model_scores", user_source)),
        roles=dict(_section(data, "roles", user_source) or DEFAULT_ROLES),
        turn_timeout_s=_int_setting(data, "turn_timeout_s", 600, 1),
        inactivity_timeout_s=_int_setting(data, "inactivity_timeout_s", 180, 0),
    )
