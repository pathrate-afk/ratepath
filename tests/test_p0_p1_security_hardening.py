"""Security regression tests for RatePath P0/P1 hardening."""

from __future__ import annotations

import pathlib

from backend.cloud_worker import WorkerState, route_worker_http_request
from backend.telegram_bot import redact_secrets


def test_redact_secrets_strips_telegram_tokens_and_keys() -> None:
    raw = (
        "Client error for url 'https://api.telegram.org/bot123456789:AAFakeSecretTokenValue1234567890/sendMessage' "
        "and ?key=AIzaFakeKey1234567890 and Bearer eyJhbGciOiJIUzI1NiJ9.payload"
    )
    redacted = redact_secrets(raw)
    assert "123456789:AAFakeSecretTokenValue1234567890" not in redacted
    assert "AIzaFakeKey1234567890" not in redacted
    assert "eyJhbGciOiJIUzI1NiJ9" not in redacted
    assert "bot[REDACTED]" in redacted


def test_cloud_worker_health_never_exposes_raw_error_or_wildcard_cors() -> None:
    st = WorkerState(last_error="Market cycle error: bot123456:AAsecret")
    health = st.to_health_dict()
    assert health["status"] == "degraded"
    assert health["has_error"] is True
    assert health["last_error"] == "internal_cycle_error"
    assert "AAsecret" not in str(health)

    raw_resp = route_worker_http_request("GET", "/health", st).decode("utf-8")
    assert "Access-Control-Allow-Origin: *" not in raw_resp
    assert "Strict-Transport-Security:" in raw_resp
    assert "X-Frame-Options: DENY" in raw_resp
    assert "AAsecret" not in raw_resp


def test_schema_sql_hardens_rls_view_and_search_path() -> None:
    schema = (pathlib.Path(__file__).resolve().parent.parent / "backend" / "schema.sql").read_text(encoding="utf-8")
    assert "WITH (security_invoker = true)" in schema
    assert "REVOKE ALL ON public.v_pending_24h_evaluations FROM anon, authenticated;" in schema
    assert "SET search_path = ''" in schema
    assert "SET search_path = public, extensions" in schema
