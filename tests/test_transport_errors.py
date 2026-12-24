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
