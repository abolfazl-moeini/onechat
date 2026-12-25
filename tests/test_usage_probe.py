"""Offline usage probes use injected HTTP and clocks."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event


def test_codex_windows_and_account_identity() -> None:
    from onechat.usage_probe import parse_codex_usage

    snapshot = parse_codex_usage(
        {
            "rate_limit": {
                "allowed": False,
                "primary_window": {"used_percent": 90, "reset_at": 2000, "reset_after_seconds": 99},
            },
            "additional_rate_limits": [
                {
                    "limit_name": "other",
                    "rate_limit": {
                        "secondary_window": {"used_percent": 50, "reset_after_seconds": 20}
                    },
                }
            ],
            "credits": {"unlimited": False, "has_credits": True},
        },
        now=1000,
        account_key=("a@example.com", "acct"),
    )
    assert snapshot.blocked and snapshot.has_credits and not snapshot.unlimited
    assert snapshot.account_key == ("a@example.com", "acct")
    assert [w.reset_at for w in snapshot.windows] == [2000, 1020]


def test_claude_model_specific_limits_do_not_block_all() -> None:
    from onechat.usage_probe import parse_claude_usage

    snapshot = parse_claude_usage(
        {"five_hour": {"utilization": 20}, "seven_day_sonnet": {"utilization": 100}}, now=1000
    )
    assert not snapshot.blocked
    assert snapshot.windows[1].applies_to_all is False


def test_claude_backoff_force_and_last_good(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "secret-value", "expiresAt": 9999999999999}})
    )
    now = [1000.0]
    calls = []

    def fetch(url, headers):
        calls.append(url)
        assert headers["Authorization"] == "Bearer secret-value"
        return (200, {"five_hour": {"utilization": 25}}) if len(calls) == 1 else (429, {})

    probe = UsageProbe(fetch=fetch, clock=lambda: now[0])
    first = probe.claude(tmp_path)
    now[0] += 100
    assert probe.claude(tmp_path, force=True) == first
    assert probe.claude(tmp_path, force=True) == first
    assert len(calls) == 2
    now[0] += 301
    probe.claude(tmp_path, force=True)
    assert len(calls) == 3


def test_codex_probe_status_and_secrets(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / "auth.json").write_text(
        json.dumps(
            {
                "tokens": {"access_token": "secret-value", "account_id": "account-1"},
                "email": "a@example.com",
            }
        )
    )
    seen = []

    def fetch(url, headers):
        seen.append((url, headers["chatgpt-account-id"]))
        return 503, {"error": "secret-value"}

    snapshot = UsageProbe(fetch=fetch, clock=lambda: 1000).codex(tmp_path)
    assert snapshot.status == "unavailable" and "secret-value" not in repr(snapshot)
    assert seen[0][1] == "account-1"
    expired = UsageProbe(fetch=lambda *_: (401, {}), clock=lambda: 1000).codex(tmp_path)
    assert expired.status == "token_expired"


def test_claude_singleflight(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "secret-value", "expiresAt": 9999999999999}})
    )
    entered, release = Event(), Event()
    calls = []

    def fetch(*_):
        calls.append(1)
        entered.set()
        release.wait(3)
        return 200, {"five_hour": {"utilization": 10}}

    probe = UsageProbe(fetch=fetch, clock=lambda: 1000)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(probe.claude, tmp_path)
        assert entered.wait(3)
        second = pool.submit(probe.claude, tmp_path)
        release.set()
        assert first.result() == second.result()
    assert len(calls) == 1


def test_rate_limit_preserves_last_good_after_stale_network_failure(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "secret-value"}})
    )
    now = [1000.0]
    responses = iter([(200, {"five_hour": {"utilization": 25}}), (503, {}), (429, {})])
    probe = UsageProbe(fetch=lambda *_: next(responses), clock=lambda: now[0])
    first = probe.claude(tmp_path)
    now[0] += 2000
    assert probe.claude(tmp_path).status == "unavailable"
    now[0] += 301
    assert probe.claude(tmp_path) == first


def test_probe_handles_http_client_exception_as_unavailable(tmp_path) -> None:
    import http.client

    from onechat.usage_probe import UsageProbe

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "secret-value"}})
    )

    def bad_http(*_):
        raise http.client.BadStatusLine("garbage")

    probe = UsageProbe(fetch=bad_http, clock=lambda: 1000.0)
    snap = probe.claude(tmp_path)
    assert snap.status == "unavailable"
    assert "secret-value" not in repr(snap)


def test_probe_handles_malformed_json_shapes_without_raising(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe, parse_codex_usage

    assert parse_codex_usage({"additional_rate_limits": 123}, now=1.0).status == "unavailable"
    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok"}}))
    probe = UsageProbe(fetch=lambda *_: (200, {"additional_rate_limits": 123}), clock=lambda: 100.0)
    assert probe.codex(tmp_path).status == "unavailable"


def test_probe_does_not_leak_global_env_token_across_profiles_by_default(
    tmp_path, monkeypatch
) -> None:
    from onechat.usage_probe import UsageProbe

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "global-account-a-token")
    profile_b = tmp_path / "profile-b"
    profile_b.mkdir()
    calls = []

    def fetch(url, headers):
        calls.append(headers)
        return 200, {"five_hour": {"utilization": 88}}

    probe = UsageProbe(fetch=fetch, clock=lambda: 1000.0)
    snap = probe.claude(profile_b)
    assert snap.status == "token_expired"
    assert calls == []


def test_codex_additional_bucket_blocked_and_metered_feature_names() -> None:
    from onechat.usage_probe import parse_codex_usage

    snap = parse_codex_usage(
        {
            "rate_limit": {"allowed": True, "limit_reached": False},
            "additional_rate_limits": [
                {
                    "metered_feature": "spark",
                    "rate_limit": {
                        "allowed": False,
                        "limit_reached": True,
                        "primary_window": {"used_percent": 100},
                    },
                },
                {
                    "rate_limit": {"primary_window": {"used_percent": 10}},
                },
            ],
        },
        now=100.0,
    )
    assert snap.blocked is True
    names = [w.name for w in snap.windows]
    assert "spark:primary_window" in names
    assert any(name.startswith("additional_") for name in names)


def test_probe_404_does_not_backoff_or_reuse_last_good(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "tok-1"}})
    )
    now = [1000.0]
    responses = iter(
        [
            (200, {"five_hour": {"utilization": 10}}),
            (404, {}),
            (200, {"five_hour": {"utilization": 20}}),
        ]
    )
    probe = UsageProbe(fetch=lambda *_: next(responses), clock=lambda: now[0])
    assert probe.claude(tmp_path).windows[0].used_percent == 10
    now[0] += 100
    assert probe.claude(tmp_path).status == "unavailable"
    now[0] += 100
    assert probe.claude(tmp_path).windows[0].used_percent == 20


def test_probe_cache_invalidates_when_account_changes_in_same_dir(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps(
            {"email": "a@example.com", "tokens": {"access_token": "tok-a", "account_id": "1"}}
        )
    )
    calls = []

    def fetch(url, headers):
        calls.append(headers["Authorization"])
        return 200, {"rate_limit": {"primary_window": {"used_percent": len(calls) * 10}}}

    probe = UsageProbe(fetch=fetch, clock=lambda: 1000.0)
    first = probe.codex(tmp_path)
    auth.write_text(
        json.dumps(
            {"email": "b@example.com", "tokens": {"access_token": "tok-b", "account_id": "2"}}
        )
    )
    second = probe.codex(tmp_path)
    assert first.account_key == ("a@example.com", "1")
    assert second.account_key == ("b@example.com", "2")
    assert len(calls) == 2


def test_probe_handles_non_mapping_payload_from_fetch(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"access_token": "tok"}}))
    probe = UsageProbe(fetch=lambda *_: (200, ["unexpected", "list"]), clock=lambda: 100.0)  # type: ignore[arg-type]
    snap = probe.codex(tmp_path)
    assert snap.status == "unavailable"


def test_empty_200_usage_is_unavailable_and_preserves_last_good(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe, parse_claude_usage, parse_codex_usage

    assert parse_codex_usage({}, now=1000).status == "unavailable"
    assert parse_claude_usage({}, now=1000).status == "unavailable"
    (tmp_path / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"accessToken": "token"}})
    )
    responses = iter([(200, {"five_hour": {"utilization": 20}}), (200, {})])
    probe = UsageProbe(fetch=lambda *_: next(responses), clock=lambda: 1000)
    first = probe.claude(tmp_path)
    assert probe.claude(tmp_path, force=True) == first


def test_unauth_backoff_ladder_and_token_change(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"tokens": {"access_token": "a"}}))
    now = [1000.0]
    calls = []

    def fetch(*_):
        calls.append(1)
        return 401, {}

    probe = UsageProbe(fetch=fetch, clock=lambda: now[0])
    for _ in range(3):
        assert probe.codex(tmp_path, force=True).status == "token_expired"
    assert len(calls) == 1
    now[0] += 1860
    probe.codex(tmp_path, force=True)
    assert len(calls) == 2
    now[0] += 3600 - 1
    probe.codex(tmp_path, force=True)
    assert len(calls) == 2
    now[0] += 1
    probe.codex(tmp_path, force=True)
    assert len(calls) == 3
    now[0] += 7200 - 1
    probe.codex(tmp_path, force=True)
    assert len(calls) == 3
    now[0] += 1
    probe.codex(tmp_path, force=True)
    assert len(calls) == 4
    auth.write_text(json.dumps({"tokens": {"access_token": "b"}}))
    probe.codex(tmp_path)
    assert len(calls) == 5


def test_codex_fingerprint_tracks_auth_json_openai_api_key(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps({"OPENAI_API_KEY": "sk-test-1"}))
    probe = UsageProbe(fetch=lambda *_: (200, {}), clock=lambda: 1000.0)
    fp1 = probe._fingerprint("codex", tmp_path)
    auth.write_text(json.dumps({}))
    fp2 = probe._fingerprint("codex", tmp_path)
    assert fp1 != fp2


def test_claude_keychain_reader_error_returns_unavailable(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    def boom(_service: str) -> str | None:
        raise OSError("keychain locked")

    probe = UsageProbe(
        fetch=lambda *_: (200, {"five_hour": {"utilization": 10}}),
        clock=lambda: 1000.0,
        use_keychain=True,
        keychain_reader=boom,
    )
    snap = probe.claude(tmp_path)
    assert snap.status == "unavailable"


def test_claude_keychain_token_rotation_changes_cache_key(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    token = ["tok-1"]
    calls = []

    def reader(_service: str) -> str:
        return json.dumps({"claudeAiOauth": {"accessToken": token[0]}})

    def fetch(*_):
        calls.append(token[0])
        return (401, {}) if token[0] == "tok-1" else (200, {"five_hour": {"utilization": 5}})

    probe = UsageProbe(
        fetch=fetch,
        clock=lambda: 1000.0,
        use_keychain=True,
        keychain_reader=reader,
    )
    assert probe.claude(tmp_path).status == "token_expired"
    token[0] = "tok-2"
    assert probe.claude(tmp_path).status == "live"
    assert calls == ["tok-1", "tok-2"]


def test_stale_unauthorized_probe_cannot_poison_cleared_cache(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / "auth.json").write_text(json.dumps({"tokens": {"access_token": "token"}}))
    entered, release = Event(), Event()
    calls = []

    def fetch(*_):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            release.wait(3)
            return 401, {}
        return 200, {"rate_limit": {"primary_window": {"used_percent": 10}}}

    probe = UsageProbe(fetch=fetch, clock=lambda: 1000)
    with ThreadPoolExecutor(1) as pool:
        result = pool.submit(probe.codex, tmp_path)
        assert entered.wait(3)
        probe.clear_auth_backoff()
        release.set()
        result.result()
    assert probe.codex(tmp_path).status == "live"
    assert len(calls) == 2


def test_api_key_account_skips_oauth_probe(tmp_path, monkeypatch) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / "auth.json").write_text(json.dumps({"OPENAI_API_KEY": "key"}))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key")
    probe = UsageProbe(fetch=lambda *_: (_ for _ in ()).throw(AssertionError("unexpected fetch")))
    assert probe.codex(tmp_path).status == "unavailable"
    assert probe.claude(tmp_path).status == "unavailable"


def test_macos_keychain_nfc_default_home_and_hex_decode(tmp_path) -> None:
    import unicodedata

    from onechat.macos_keychain import claude_keychain_service_name, decode_mac_keychain_secret
    from onechat.usage_probe import UsageProbe

    name = str(tmp_path / "café")
    assert claude_keychain_service_name(name) == claude_keychain_service_name(
        unicodedata.normalize("NFD", name)
    )
    assert claude_keychain_service_name(tmp_path / ".claude", default_home=tmp_path) == (
        "Claude Code-credentials"
    )
    raw = '{"claudeAiOauth":{"accessToken":"token"}}'
    assert decode_mac_keychain_secret(raw.encode().hex()) == raw
    calls = []
    probe = UsageProbe(keychain_reader=lambda service: calls.append(service) or raw)
    assert probe.claude(tmp_path).status == "token_expired"
    assert not calls


def test_keychain_is_opt_in_and_uses_profile_account_email(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    (tmp_path / ".claude.json").write_text(
        json.dumps({"oauthAccount": {"emailAddress": "a@b.test"}})
    )
    calls = []

    def reader(service):
        calls.append(service)
        return json.dumps({"claudeAiOauth": {"accessToken": "keychain-token"}})

    def fetch(url, headers):
        assert headers["Authorization"] == "Bearer keychain-token"
        return 200, {"five_hour": {"utilization": 5}}

    probe = UsageProbe(fetch=fetch, clock=lambda: 1000, use_keychain=True, keychain_reader=reader)
    snap = probe.claude(tmp_path)
    assert snap.status == "live" and snap.account_key == ("a@b.test", None)
    assert len(calls) == 1
    # Repeated calls inside the 90s fresh window must not re-invoke security.
    assert probe.claude(tmp_path).status == "live"
    assert probe.claude(tmp_path).status == "live"
    assert len(calls) == 1


def test_keychain_missing_or_denied_returns_unavailable_without_lockout(tmp_path) -> None:
    from onechat.usage_probe import UsageProbe

    raw: list[str | None] = [None]
    fetches = []

    def fetch(*_):
        fetches.append(1)
        return 200, {"five_hour": {"utilization": 10}}

    probe = UsageProbe(
        fetch=fetch,
        clock=lambda: 1000.0,
        use_keychain=True,
        keychain_reader=lambda _s: raw[0],
    )
    assert probe.claude(tmp_path).status == "unavailable"
    assert fetches == []
    # Once Keychain unlocks immediately, a probe must not be blocked by a 401 lockout.
    raw[0] = json.dumps({"claudeAiOauth": {"accessToken": "unlocked"}})
    assert probe.claude(tmp_path, force=True).status == "live"
    assert len(fetches) == 1
