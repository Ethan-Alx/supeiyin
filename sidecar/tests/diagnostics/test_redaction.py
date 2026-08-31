from supeiyin.diagnostics.redaction import redact


def test_redactor_removes_headers_keys_and_sas_signatures() -> None:
    source = (
        "Ocp-Apim-Subscription-Key: abc123secret "
        "api_key=another-secret "
        "https://example.blob.core.windows.net/result.zip?se=2099-01-01&sig=sas-secret"
    )

    safe = redact(source)

    assert "abc123secret" not in safe
    assert "another-secret" not in safe
    assert "sas-secret" not in safe
    assert safe.count("[REDACTED]") >= 3
