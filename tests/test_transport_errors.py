import pytest


def test_transport_classification_precedence() -> None:
    from onechat.transport import classify_transport_error, is_proxy_or_waf_html_error

    assert is_proxy_or_waf_html_error(403, "<html>Access denied Cloudflare</html>")
    assert not is_proxy_or_waf_html_error(403, '{"error":"Access denied"}')
    assert (
        classify_transport_error(RuntimeError("tunnel setup failed: HTTP 407"))[0] == "proxy_auth"
    )
    assert classify_transport_error(RuntimeError("trace_id=15023 id=14032 eof"))[0] == "other"
    assert classify_transport_error(RuntimeError("HTTP 503"))[0] == "retryable_transport"


def test_transport_partial_output_is_never_pre_send() -> None:
    import ssl

    from onechat.transport import classify_transport_error

    exc = RuntimeError("Connection error.")
    exc.__cause__ = ssl.SSLCertVerificationError("certificate verify failed")
    assert classify_transport_error(exc)[0] == "pre_send_transient"
    assert classify_transport_error(exc, text="partial")[0] != "pre_send_transient"
    assert classify_transport_error(exc, output_tokens=1)[0] != "pre_send_transient"


def test_typed_nested_transport_errors_have_safe_hints() -> None:
    import socket
    import ssl

    from onechat.transport import classify_transport_error

    for cause, hint in (
        (ssl.SSLCertVerificationError("bad certificate"), "tls_certificate"),
        (socket.gaierror("DNS failure"), "dns"),
    ):
        exc = RuntimeError("Connection error.")
        exc.__cause__ = cause
        assert classify_transport_error(exc) == ("pre_send_transient", hint)


def test_explicit_auth_and_quota_statuses_are_not_overridden_by_body_text() -> None:
    from onechat.transport import classify_transport_error

    assert classify_transport_error(
        RuntimeError("invalid key near status 503 unexpected eof"),
        status_code=401,
        body="status 503",
    ) == ("other", None)
    assert classify_transport_error(
        RuntimeError("rate limit exceeded after status 503"),
        status_code=429,
        body="status 503",
    ) == ("other", None)


def test_explicit_status_403_and_400_ignore_conflicting_body_codes() -> None:
    from onechat.transport import classify_transport_error

    assert classify_transport_error(
        RuntimeError("HTTP 403"), status_code=403, body='{"error":"status 407 upstream"}'
    ) == ("other", None)
    assert classify_transport_error(
        RuntimeError("HTTP 400"), status_code=400, body="upstream said HTTP 503"
    ) == ("other", None)


def test_waf_detection_does_not_match_html_words_or_cloudflare_in_plain_text() -> None:
    from onechat.transport import is_proxy_or_waf_html_error

    assert not is_proxy_or_waf_html_error(403, '{"error":"do not use <body> or <head>"}')
    assert not is_proxy_or_waf_html_error(503, "upstream cloudflare dns failure")
    assert is_proxy_or_waf_html_error(403, "<!DOCTYPE html><html><body>Just a moment</body></html>")


def test_local_proxy_refusal_is_pre_send_transient_not_cdp_structural() -> None:
    from onechat.transport import classify_transport_error

    assert classify_transport_error(RuntimeError("connection refused 127.0.0.1:7890")) == (
        "pre_send_transient",
        "connection_refused",
    )
    assert classify_transport_error(RuntimeError("cannot connect to localhost:7890"))[0] == (
        "other"
    )
    assert classify_transport_error(RuntimeError("connection refused on cdp port 9222"))[0] == (
        "structural_local"
    )


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("MCP server posthog: AuthRequired / 401 unauthorized", "plugin_mcp_auth"),
        ("prompt is too long; rate limit", "context_overflow"),
        ("credit balance is too low", "billing_credits"),
        ("You've hit your session limit", "session_quota"),
        ("runner local error: executable not found", "runner_local"),
        ("401 unauthorized", None),
        ("TypeError in woocommerce billing webhook handler", None),
        ("billing_error: your account is inactive", "billing_credits"),
        ("WordPress plugin build failed after error: " + "x" * 200 + " 401 unauthorized", None),
        ("MCP server linear returned 401 unauthorized", "plugin_mcp_auth"),
        (
            'Model unavailable: foo/bar {"error":{"type":"provider.no-route",'
            '"message":"Model unavailable"}}',
            "model_unavailable",
        ),
        ("No endpoints found for vendor/model-x", "model_unavailable"),
        ("This model models/old-model is no longer available to new users", "model_unavailable"),
        ("invalid prompt syntax: unexpected token", None),
        ("unit test failed for user model serializer", None),
    ],
)
def test_cli_failure_text_categories(text, kind) -> None:
    from onechat.transport import classify_cli_failure_text

    assert classify_cli_failure_text(text) == kind


def test_http_404_model_unavailable_classification() -> None:
    from onechat.transport import classify_transport_error

    assert classify_transport_error(
        RuntimeError("NotFound"),
        status_code=404,
        body='{"error":{"code":404,"message":"This model models/x is no longer available"}}',
    ) == ("model_unavailable", "model_unavailable")
    assert classify_transport_error(
        RuntimeError("NotFound"),
        status_code=404,
        body='{"error":{"code":404,"message":"Route /v1/unknown not found"}}',
    ) == ("other", None)
