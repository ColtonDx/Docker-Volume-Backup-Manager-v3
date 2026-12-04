"""Notification channel settings (no Docker, no network).

Covers:
- email channels saved with the UI's keys, the canonical keys, or the older
  documented keys all send (smtplib is replaced by a recording stub);
- SMTP credentials: the password is masked in API responses, a masked value
  sent back keeps the stored one, and the test endpoint logs in with it;
- generic webhooks: URL and headers are masked and survive a masked round
  trip, and the configured HTTP method is used and validated.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from app.secrets_mask import SENTINEL


# ----------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from fastapi.testclient import TestClient

    from app.auth import get_current_user
    from app.database import init_db
    from app.main import app

    init_db()
    app.dependency_overrides[get_current_user] = lambda: "admin"
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)


class FakeSMTP:
    """Records what NotificationService does with smtplib.SMTP."""

    instances: list["FakeSMTP"] = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.started_tls = False
        self.login_args = None
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        self.started_tls = True

    def login(self, user, password):
        self.login_args = (user, password)

    def send_message(self, msg):
        self.messages.append(msg)


@pytest.fixture
def smtp():
    FakeSMTP.instances = []
    with patch("app.services.notification_service.smtplib.SMTP", FakeSMTP):
        yield FakeSMTP


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code
        self.is_success = 200 <= status_code < 300


@pytest.fixture
def http():
    """Replace outbound HTTP and DNS checks; record each request."""
    calls = []

    def fake_request(method, url, **kwargs):
        calls.append({"method": method, "url": url, **kwargs})
        return FakeResponse(200)

    with patch("app.services.notification_service.httpx.request", side_effect=fake_request), \
         patch("app.services.notification_service._validate_outbound_url"):
        yield calls


_n = iter(range(1, 1_000_000))


def _create(client, type_, config, events=("failure",)):
    resp = client.post("/api/notifications", json={
        "name": f"chan-{next(_n)}", "type": type_, "config": config, "events": list(events),
    })
    assert resp.status_code == 201, resp.text
    return resp.json()


def _stored_config(channel_id):
    from app.database import SessionLocal
    from app.models import NotificationChannel

    db = SessionLocal()
    try:
        return json.loads(db.get(NotificationChannel, channel_id).config_json)
    finally:
        db.close()


# ----------------------------------------------------------------------
# Email: key mismatch and legacy fallback
# ----------------------------------------------------------------------

UI_EMAIL = {
    "smtp_host": "smtp.example.test", "smtp_port": 2525, "use_tls": False,
    "from_address": "dvbm@example.test", "to_addresses": ["alice@example.test", "jsmith@example.test"],
}


@pytest.mark.parametrize("config", [
    pytest.param(UI_EMAIL, id="canonical"),
    pytest.param({
        "smtp_host": "smtp.example.test", "smtp_port": 2525, "use_tls": False,
        "from_email": "dvbm@example.test", "to_emails": "alice@example.test, jsmith@example.test",
    }, id="legacy-ui-keys"),
    pytest.param({
        "smtp_host": "smtp.example.test", "smtp_port": "2525", "use_tls": False,
        "from_addr": "dvbm@example.test", "to_addr": "alice@example.test;jsmith@example.test",
    }, id="legacy-documented-keys"),
])
def test_email_test_endpoint_sends_for_each_key_shape(client, smtp, config):
    ch = _create(client, "email", config)
    resp = client.post(f"/api/notifications/{ch['id']}/test")
    assert resp.json() == {"success": True, "message": "Test notification sent successfully"}

    [server] = smtp.instances
    assert (server.host, server.port) == ("smtp.example.test", 2525)
    assert server.timeout
    assert server.started_tls is False
    assert server.login_args is None
    [msg] = server.messages
    assert msg["From"] == "dvbm@example.test"
    assert msg["To"] == "alice@example.test, jsmith@example.test"


def test_canonical_keys_win_over_legacy(smtp):
    from app.services.notification_service import notification_service

    notification_service._send("email", {
        "smtp_host": "smtp.example.test", "use_tls": False,
        "from_address": "new@example.test", "from_email": "old@example.test",
        "to_addresses": ["new-to@example.test"], "to_emails": "old-to@example.test",
    }, "job", "failure", "boom")
    [msg] = smtp.instances[0].messages
    assert msg["From"] == "new@example.test"
    assert msg["To"] == "new-to@example.test"


def test_email_without_recipients_reports_failure(client, smtp):
    ch = _create(client, "email", {"smtp_host": "smtp.example.test"})
    body = client.post(f"/api/notifications/{ch['id']}/test").json()
    assert body["success"] is False
    assert "recipient" in body["message"]
    assert smtp.instances == []


def test_notify_event_sends_ui_configured_email(client, smtp):
    """A backup failure reaches a channel saved with the UI's (canonical) keys."""
    from app.services.notification_service import notification_service

    _create(client, "email", UI_EMAIL, events=["failure"])
    notification_service.notify_event("failure", "job-x", "it broke")
    sent = [m for s in smtp.instances for m in s.messages if "job-x" in m["Subject"]]
    assert sent and sent[0]["To"] == "alice@example.test, jsmith@example.test"


# ----------------------------------------------------------------------
# Email: SMTP authentication
# ----------------------------------------------------------------------

def test_smtp_password_masked_preserved_and_used(client, smtp):
    ch = _create(client, "email", {
        **UI_EMAIL, "use_tls": True, "smtp_username": "demo-user", "smtp_password": "s3cret-pass",
    })
    assert ch["config"]["smtp_password"] == SENTINEL
    assert ch["config"]["smtp_username"] == "demo-user"
    listed = {c["id"]: c for c in client.get("/api/notifications").json()}
    assert listed[ch["id"]]["config"]["smtp_password"] == SENTINEL
    assert "s3cret-pass" not in client.get(f"/api/notifications/{ch['id']}").text

    # The UI sends the masked value back unchanged when editing other fields.
    edited = dict(ch["config"], from_address="other@example.test")
    resp = client.put(f"/api/notifications/{ch['id']}", json={"config": edited})
    assert resp.status_code == 200, resp.text
    assert _stored_config(ch["id"])["smtp_password"] == "s3cret-pass"

    assert client.post(f"/api/notifications/{ch['id']}/test").json()["success"] is True
    [server] = smtp.instances
    assert server.started_tls is True
    assert server.login_args == ("demo-user", "s3cret-pass")
    assert server.messages[0]["From"] == "other@example.test"


def test_legacy_smtp_user_key_logs_in(smtp):
    from app.services.notification_service import notification_service

    notification_service._send("email", {
        "smtp_host": "smtp.example.test", "use_tls": False, "smtp_user": "old-user",
        "smtp_password": "pw", "to_addresses": "a@example.test",
    }, "job", "failure", "boom")
    assert smtp.instances[0].login_args == ("old-user", "pw")


# ----------------------------------------------------------------------
# Webhook: masking and method
# ----------------------------------------------------------------------

WEBHOOK = {
    "url": "https://hooks.example.test/notify?token=url-token",
    "method": "PUT",
    "headers": {"Authorization": "Bearer header-token"},
}


def test_webhook_url_and_headers_masked_and_round_trip(client, http):
    ch = _create(client, "webhook", WEBHOOK)
    assert ch["config"]["url"] == SENTINEL
    assert ch["config"]["headers"] == SENTINEL
    assert ch["config"]["method"] == "PUT"
    for resp in (client.get("/api/notifications"), client.get(f"/api/notifications/{ch['id']}")):
        assert "url-token" not in resp.text
        assert "header-token" not in resp.text

    # Save the masked config back (as the edit dialog does), changing only the method.
    resp = client.put(f"/api/notifications/{ch['id']}", json={"config": dict(ch["config"], method="PATCH")})
    assert resp.status_code == 200, resp.text
    stored = _stored_config(ch["id"])
    assert stored["url"] == WEBHOOK["url"]
    assert stored["headers"] == WEBHOOK["headers"]
    assert stored["method"] == "PATCH"

    assert client.post(f"/api/notifications/{ch['id']}/test").json()["success"] is True
    [call] = http
    assert call["method"] == "PATCH"
    assert call["url"] == WEBHOOK["url"]
    assert call["headers"] == {"Authorization": "Bearer header-token"}
    assert call["json"]["source"] == "dvbm"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "post"])
def test_webhook_method_honored(http, method):
    from app.services.notification_service import notification_service

    notification_service._send("webhook", dict(WEBHOOK, method=method), "job", "failure", "boom")
    assert http[0]["method"] == method.upper()
    assert http[0]["json"]["event"] == "failure"


def test_webhook_get_sends_query_params(http):
    from app.services.notification_service import notification_service

    notification_service._send("webhook", dict(WEBHOOK, method="GET"), "job", "failure", "boom")
    assert http[0]["method"] == "GET"
    assert "json" not in http[0]
    assert http[0]["params"]["job_name"] == "job"


def test_webhook_default_method_is_post_and_string_headers_parse(http):
    from app.services.notification_service import notification_service

    notification_service._send("webhook", {"url": WEBHOOK["url"], "headers": '{"X-A": "1"}'}, "job", "success", "ok")
    assert http[0]["method"] == "POST"
    assert http[0]["headers"] == {"X-A": "1"}


def test_webhook_rejects_unsupported_method(client, http):
    from app.services.notification_service import notification_service

    resp = client.post("/api/notifications", json={
        "name": "bad-method", "type": "webhook", "config": dict(WEBHOOK, method="DELETE"), "events": [],
    })
    assert resp.status_code == 422
    assert "DELETE" in resp.json()["detail"]

    ch = _create(client, "webhook", WEBHOOK)
    resp = client.put(f"/api/notifications/{ch['id']}", json={"config": dict(ch["config"], method="TRACE")})
    assert resp.status_code == 422
    assert _stored_config(ch["id"])["method"] == "PUT"

    # A config stored before validation existed fails at send time, not silently.
    with pytest.raises(ValueError, match="Unsupported webhook method"):
        notification_service._send("webhook", dict(WEBHOOK, method="DELETE"), "job", "failure", "boom")
    assert http == []


def test_webhook_rejects_invalid_headers(client):
    resp = client.post("/api/notifications", json={
        "name": "bad-headers", "type": "webhook", "config": dict(WEBHOOK, headers="not json"), "events": [],
    })
    assert resp.status_code == 422


def test_webhook_error_does_not_echo_url():
    from app.services.notification_service import notification_service

    with patch("app.services.notification_service.httpx.request", return_value=FakeResponse(403)), \
         patch("app.services.notification_service._validate_outbound_url"):
        ok, msg = notification_service.send_test("webhook", WEBHOOK)
    assert ok is False
    assert "403" in msg
    assert "url-token" not in msg
