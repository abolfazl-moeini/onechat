"""Plan 02 redaction tests: secret prefixes + configured env var values."""

from __future__ import annotations

from onechat.redact import make_redactor, redact


def test_masks_known_prefixes() -> None:
    text = "key sk-abcdefghijklmnop1234 and AIzaSyB1234567890abcdefghijklmnopqrstuvw leaked"
    out = redact(text)
    assert "sk-abcdefghijklmnop1234" not in out
    assert "AIzaSyB1234567890abcdefghijklmnopqrstuvw" not in out
    assert "[REDACTED]" in out


def test_masks_values_of_configured_env_vars(monkeypatch: object) -> None:
    import os

    os.environ["ASF_TEST_TOKEN"] = "super-secret-token-value-123"
    try:
        make = make_redactor(["ASF_TEST_TOKEN", "ABSENT_VAR"])
        out = make("error calling with super-secret-token-value-123 inside")
        assert "super-secret-token-value-123" not in out
        assert "[REDACTED]" in out
    finally:
        del os.environ["ASF_TEST_TOKEN"]


def test_masks_empty_env_value_is_noop() -> None:
    make = make_redactor(["DEFINITELY_UNSET_VAR_42"])
    assert make("plain text") == "plain text"


def test_no_false_positives_on_code_identifiers() -> None:
    """T04: snake_case identifiers that merely start with sk/ask must survive verbatim."""
    text = "skill_targets task_description skip_git_repo_check desktop_layout"
    assert redact(text) == text


def test_redacts_real_provider_tokens() -> None:
    """T04: real provider token shapes are masked (provider-prefixed, Bearer, URL userinfo)."""
    samples = [
        "sk-proj-9f8e7d6c5b4a3210fedcba9876543210ab",
        "sk-ant-api03-9f8e7d6c5b4a3210fedcba9876543210",
        "gsk_9f8e7d6c5b4a3210987654321",
        "nvapi-9f8e7d6c5b4a3210fedcba9876543210",
        "ya29.a0AfB_9f8e7d6c5b4a3210fedcba98765432",
        "ghp_9f8e7d6c5b4a32109876543210987654321ab",
        "github_pat_11ABCDEF2_9f8e7d6c5b4a32109876",
        "Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature",
        "https://user:supersecret1@api.example.com/v1",
        "AKIAIOSFODNN7EXAMPLE",
    ]
    for token in samples:
        out = redact(f"failed around {token} endpoint")
        assert token not in out, f"token survived: {token}"
        assert "[REDACTED]" in out


def test_make_redactor_ignores_short_env_values(monkeypatch) -> None:
    """T04: tiny env values would false-positive everywhere; they are skipped."""
    monkeypatch.setenv("ASF_TINY", "1")
    make = make_redactor(["ASF_TINY"])
    assert make("v1 and 1") == "v1 and 1"


def test_diagnostic_redaction_preserves_public_text() -> None:
    from onechat.redact import redact_diagnostic

    text = 'password="abc123456" "token": true max_tokens=4000 alice@example.com /Users/alice/work'
    assert redact(text) == text
    assert redact_diagnostic(text) != text
    assert redact("Bearer abcdefghijkl") == "Bearer [REDACTED]"


def test_diagnostic_headers_and_values() -> None:
    from onechat.redact import redact_diagnostic

    for name in (
        "proxy-authorization",
        "authorization",
        "set-cookie",
        "cookie",
        "x-api-key",
        "x-auth-token",
    ):
        text = f'{name}: "secretvalue123"; status=502'
        out = redact_diagnostic(text)
        assert "secretvalue123" not in out
        assert "status=502" in out
        assert redact_diagnostic(out) == out
    for text in (
        '{"accessToken":"secretvalue123"}',
        "token=secretvalue123&x=1",
        r'{"password":"secretvalue123\"suffix"}',
    ):
        assert "secretvalue123" not in redact_diagnostic(text)
        assert redact_diagnostic(redact_diagnostic(text)) == redact_diagnostic(text)


def test_diagnostic_false_positives_and_paths() -> None:
    from onechat.redact import redact_diagnostic

    safe = (
        "pkg@1.2.3 git@github.com:org/repo.git session_id=abcdefgh max_tokens=4000 "
        "max-tokens: 100 token_count=12 task_token=abcdefgh token: null token: true token=abc"
    )
    assert redact_diagnostic(safe) == safe
    out = redact_diagnostic(
        "سلام alice@example.com /Users/alice/work /home/bob/work C:\\Users\\Admin\\work"
    )
    assert "alice@example.com" not in out
    assert "/Users/alice/" not in out and "/home/bob/" not in out
    assert "Admin" not in out


def test_secret_redactor_masks_headers_and_kv_without_stripping_paths() -> None:
    from onechat.redact import redact_secrets

    out = redact_secrets(
        'Cookie: sid=secret123\npassword="secretpass" /Users/alice/work alice@example.com'
    )
    assert "secret123" not in out
    assert "secretpass" not in out
    assert "/Users/alice/work" in out
    assert "alice@example.com" in out


def test_diagnostic_configured_secrets(monkeypatch) -> None:
    from onechat.redact import make_diagnostic_redactor

    monkeypatch.setenv("ONECHAT_TEST_SECRET", "configured-secret-value")
    clean = make_diagnostic_redactor(["ONECHAT_TEST_SECRET"], ["inline-secret-value"])
    assert clean("configured-secret-value inline-secret-value") == "[REDACTED] [REDACTED]"


def test_diagnostic_preserves_nonsecret_quoted_values() -> None:
    from onechat.redact import redact_diagnostic

    text = '{"token":"true","secret":"null","password":"abc"}'
    assert redact_diagnostic(text) == text


def test_diagnostic_masks_all_cookie_header_pairs() -> None:
    from onechat.redact import redact_diagnostic

    cookie = redact_diagnostic("Cookie: session=supersecret; cf_clearance=xyz123456; status=502")
    assert "supersecret" not in cookie
    assert "cf_clearance" not in cookie
    assert "xyz123456" not in cookie
    assert "status=502" in cookie
    assert redact_diagnostic(cookie) == cookie

    set_cookie = redact_diagnostic("Set-Cookie: sid=abc; __Secure-token=secret9999; HttpOnly")
    assert "sid=abc" not in set_cookie
    assert "__Secure-token" not in set_cookie
    assert "secret9999" not in set_cookie
    assert "HttpOnly" in set_cookie
    assert redact_diagnostic(set_cookie) == set_cookie


def test_diagnostic_set_cookie_comma_folded_values_do_not_leak() -> None:
    from onechat.redact import redact_diagnostic

    out = redact_diagnostic("Set-Cookie: a=1; Path=/, session2=topsecretvalue123; Secure")
    assert "topsecretvalue123" not in out
    assert "Secure" in out
    assert redact_diagnostic(out) == out


def test_diagnostic_masks_medium_short_secret_values_but_keeps_placeholders() -> None:
    from onechat.redact import redact_diagnostic

    text = 'password="hunter", "secret":"1234", token=hunter7, "apiKey":"abcd"'
    out = redact_diagnostic(text)
    for leaked in ("hunter", "1234", "hunter7", "abcd"):
        assert leaked not in out
    safe = '{"token":"true","secret":"null","password":"abc"} token=abc'
    assert redact_diagnostic(safe) == safe


def test_redact_pem_and_two_pass_json() -> None:
    import json

    from onechat.redact import redact_json, redact_tree

    pem = "-----BEGIN PRIVATE KEY-----\nprivate material\n-----END PRIVATE KEY-----"
    token = "sk-abcdefghijklmnop123456"
    tree = {"nested": [pem, ("line\n" + token, 3, False, None)]}
    cleaned = redact_tree(tree)
    encoded = redact_json(tree)
    assert "private material" not in encoded and token not in encoded
    assert json.loads(encoded)["nested"][0] == "[REDACTED]"
    assert redact_tree(cleaned) == cleaned


def test_redact_diagnostic_masks_single_quoted_dict_keys() -> None:
    from onechat.redact import redact_diagnostic

    raw = (
        "{'Authorization': 'Basic dXNlcjpwYXNz', 'x-api-key': 'secret-key-999', "
        "'access_token': 'tok_secret_12345', 'password': 'my-db-password'}"
    )
    cleaned = redact_diagnostic(raw)
    for leaked in ("dXNlcjpwYXNz", "secret-key-999", "tok_secret_12345", "my-db-password"):
        assert leaked not in cleaned
