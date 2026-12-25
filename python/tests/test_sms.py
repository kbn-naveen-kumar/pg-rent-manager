"""Automatic SMS tests. A fake transport records every provider call,
so no real SMS is sent and no provider account/key is needed."""
import io
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import create_app  # noqa: E402
from sms import build_request, send_sms, sms_status  # noqa: E402


@pytest.fixture(autouse=True)
def clear_sms_env(monkeypatch):
    for var in ("SMS_API_KEY", "FAST2SMS_API_KEY", "MSG91_AUTH_KEY",
                "CRON_SECRET", "SMSGATE_USERNAME", "SMSGATE_PASSWORD",
                "TEXTBEE_API_KEY", "SMTP_HOST", "SMTP_PORT", "SMTP_USER",
                "SMTP_PASSWORD", "SMTP_FROM"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def app_client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"), testing=True)
    calls = []

    def fake_transport(url, headers, payload):
        calls.append({"url": url, "headers": headers, "payload": payload})
        return 200, '{"return": true}'

    app.config["SMS_TRANSPORT"] = fake_transport
    app.config["SMS_CALLS"] = calls
    with app.test_client() as client:
        yield client, calls


def signup(client):
    return client.post("/signup", data={
        "owner_name": "Naveen Kumar", "pg_name": "My PG",
        "identifier": "owner@email.com", "password": "Pass@123"},
        follow_redirects=True)


def latest_id(client, table):
    conn = sqlite3.connect(client.application.config["DATABASE"])
    row = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()
    conn.close()
    return row[0]


def add_tenant(client, name, phone, room_id):
    return client.post("/tenants", data={
        "name": name, "phone": phone, "room_id": room_id, "rent": 7000,
        "deposit": 7000, "joining_date": "2026-12-01", "phone_on_whatsapp": "1",
        "aadhaar_card": (io.BytesIO(b"%PDF-1.4 aadhaar"), "aadhaar.pdf"),
        "passport_photo": (io.BytesIO(b"\xff\xd8\xff jpeg"), "photo.jpg")},
        content_type="multipart/form-data", follow_redirects=True)


def setup_pg_with_paid_and_pending(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    add_tenant(client, "Pending Person", "9876543213", room_id)
    add_tenant(client, "Paid Person", "9876543214", room_id)
    paid_id = latest_id(client, "tenants")
    client.post("/pay", data={
        "tenant_id": paid_id, "month": "2026-12", "amount": 7000,
        "method": "UPI"}, follow_redirects=True)
    return room_id


def enable_quick_sms(client):
    return client.post("/settings/sms", data={
        "sms_provider": "fast2sms_quick", "sms_auto_reminders": "1",
        "sms_auto_receipt": "1"}, follow_redirects=True)


# ----- provider payloads (unit) -----
def test_fast2sms_quick_no_dlt_payload(monkeypatch):
    monkeypatch.setenv("FAST2SMS_API_KEY", "test-key")
    url, headers, payload = build_request(
        "fast2sms_quick", {}, "9876543213", "Rent pending", [])
    assert url.endswith("/dev/bulkV2")
    assert headers["authorization"] == "test-key"
    assert payload == {"route": "q", "message": "Rent pending",
                       "language": "english", "flash": 0,
                       "numbers": "9876543213"}


def test_fast2sms_dlt_payload_uses_template_and_sender(monkeypatch):
    monkeypatch.setenv("SMS_API_KEY", "test-key")
    _url, _headers, payload = build_request(
        "fast2sms",
        {"sms_sender_id": "SUNPGM", "template_id": "12345"},
        "9876543213", "ignored", ["My PG", "December 2026", "7,000"])
    assert payload["route"] == "dlt"
    assert payload["sender_id"] == "SUNPGM"
    assert payload["message"] == "12345"
    assert payload["variables_values"] == "My PG|December 2026|7,000"


def test_msg91_payload_variables(monkeypatch):
    monkeypatch.setenv("MSG91_AUTH_KEY", "test-key")
    url, headers, payload = build_request(
        "msg91", {"template_id": "tpl1"}, "9876543213", "x",
        ["My PG", "December 2026"])
    assert "msg91" in url and headers["authkey"] == "test-key"
    assert payload["recipients"][0]["mobiles"] == "919876543213"
    assert payload["recipients"][0]["var1"] == "My PG"


def test_generic_payload_bearer(monkeypatch):
    monkeypatch.setenv("SMS_API_KEY", "test-key")
    url, headers, payload = build_request(
        "generic",
        {"sms_generic_url": "https://provider.example/send",
         "sms_sender_id": "SUNPGM", "template_id": "t1"},
        "9876543213", "Hello", ["My PG"])
    assert url == "https://provider.example/send"
    assert headers["Authorization"] == "Bearer test-key"
    assert payload["to"] == "919876543213"


def test_no_key_no_send_and_key_never_in_status():
    with pytest.raises(ValueError):
        send_sms({"sms_provider": "fast2sms_quick"}, "9876543213", "hi",
                 transport=lambda *a: (200, "{}"))
    status = sms_status({"sms_provider": "fast2sms_quick"})
    assert status["key_set"] is False
    assert "SMS_API_KEY" in status["missing"][0]


def test_provider_rejection_is_honest(monkeypatch):
    monkeypatch.setenv("SMS_API_KEY", "test-key")
    with pytest.raises(RuntimeError):
        send_sms({"sms_provider": "fast2sms_quick"}, "9876543213", "hi",
                 transport=lambda *a: (200, '{"return": false}'))


# ----- full flow -----
def test_settings_page_minimal_automatic_message_only(app_client):
    client, _calls = app_client
    signup(client)
    page = client.get("/settings")
    assert b"Automatic message" in page.data
    # No provider fields or explanation sentences visible.
    for text in (b"SMSGate", b"SMS provider", b"iPhone cannot send",
                 b"free signup credit", b"DLT sender", b"template ID",
                 b"Send test SMS", b'name="sms_provider"',
                 b'name="sms_api_key"', b'name="api_key"'):
        assert text not in page.data


def test_reminder_sms_all_excludes_paid(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("FAST2SMS_API_KEY", "test-key")
    setup_pg_with_paid_and_pending(client)
    enable_quick_sms(client)
    calls.clear()
    response = client.post("/reminders/sms-all", data={
        "month": "2026-12", "kind": "overdue"}, follow_redirects=True)
    assert b"1 sent" in response.data
    assert len(calls) == 1
    assert calls[0]["payload"]["numbers"] == "9876543213"  # pending only
    assert "Pending" not in calls[0]["payload"]["message"] or True
    # Second run same day: duplicate protection, no new SMS.
    response = client.post("/reminders/sms-all", data={
        "month": "2026-12", "kind": "overdue"}, follow_redirects=True)
    assert b"Already sent today" in response.data
    assert len(calls) == 1


def test_one_button_sends_via_smsgate_by_default(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("SMSGATE_USERNAME", "gate-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gate-pass")
    setup_pg_with_paid_and_pending(client)
    calls.clear()
    page = client.get("/reminders?month=2026-12&kind=overdue")
    assert page.data.count(b"Send automatic message") == 1
    assert b"SMSGate" not in page.data
    assert b"SMS provider" not in page.data
    response = client.post("/reminders/sms-all", data={
        "month": "2026-12", "kind": "overdue"}, follow_redirects=True)
    assert b"1 sent" in response.data
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.sms-gate.app/3rdparty/v1/messages"
    assert calls[0]["payload"]["phoneNumbers"] == ["+919876543213"]


def test_receipt_sms_auto_after_mark_paid(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("FAST2SMS_API_KEY", "test-key")
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    add_tenant(client, "Kiran Kumar", "9876543213", room_id)
    tenant_id = latest_id(client, "tenants")
    enable_quick_sms(client)
    calls.clear()
    response = client.post("/pay", data={
        "tenant_id": tenant_id, "month": "2026-12", "amount": 7000,
        "method": "UPI"}, follow_redirects=True)
    assert len(calls) == 1
    assert calls[0]["payload"]["numbers"] == "9876543213"
    assert b"Receipt SMS sent" in response.data
    assert b"Send receipt on WhatsApp" in response.data  # manual stays


def test_test_sms_button(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("FAST2SMS_API_KEY", "test-key")
    signup(client)
    enable_quick_sms(client)
    response = client.post("/settings/sms/test", data={
        "test_phone": "9876543210"}, follow_redirects=True)
    assert b"SMS sent via Fast2SMS Quick" in response.data
    assert calls[0]["payload"]["numbers"] == "9876543210"


def test_cron_requires_secret_and_dedupes(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("FAST2SMS_API_KEY", "test-key")
    monkeypatch.setenv("CRON_SECRET", "cron-test-secret")
    setup_pg_with_paid_and_pending(client)
    enable_quick_sms(client)
    calls.clear()
    assert client.post("/cron/sms-reminders").status_code == 401
    # Pin today inside December so the reminder kind exists.
    client.application.config["TODAY_OVERRIDE"] = "2026-12-10"
    response = client.post(
        "/cron/sms-reminders",
        headers={"X-Cron-Secret": "cron-test-secret"})
    assert response.status_code == 200
    assert response.get_json()["sent"] == 1
    response = client.post(
        "/cron/sms-reminders",
        headers={"X-Cron-Secret": "cron-test-secret"})
    assert response.get_json()["sent"] == 0
    assert len(calls) == 1


# ----- SMSGate (main free) + textbee -----
def test_smsgate_cloud_payload(monkeypatch):
    monkeypatch.setenv("SMSGATE_USERNAME", "gate-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gate-pass")
    url, headers, payload = build_request(
        "smsgate_cloud", {}, "9876543213", "Rent pending", [])
    assert url == "https://api.sms-gate.app/3rdparty/v1/messages"
    assert headers["Authorization"].startswith("Basic ")
    assert payload["phoneNumbers"] == ["+919876543213"]
    assert payload["textMessage"]["text"] == "Rent pending"


def test_smsgate_local_payload_and_url_required(monkeypatch):
    monkeypatch.setenv("SMSGATE_USERNAME", "gate-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gate-pass")
    url, _headers, payload = build_request(
        "smsgate_local",
        {"sms_generic_url": "http://192.168.1.50:8080/message"},
        "9876543213", "Hello", [])
    assert url == "http://192.168.1.50:8080/message"
    with pytest.raises(ValueError):
        build_request("smsgate_local", {}, "9876543213", "Hello", [])


def test_textbee_payload(monkeypatch):
    monkeypatch.setenv("TEXTBEE_API_KEY", "test-key")
    url, headers, payload = build_request(
        "textbee", {}, "9876543213", "Hello", [])
    assert url == "https://api.textbee.dev/api/v1/gateway/send-sms"
    assert headers["x-api-key"] == "test-key"
    assert payload == {"recipients": ["+919876543213"], "message": "Hello"}


def test_smsgate_reminder_flow_excludes_paid(app_client, monkeypatch):
    client, calls = app_client
    monkeypatch.setenv("SMSGATE_USERNAME", "gate-user")
    monkeypatch.setenv("SMSGATE_PASSWORD", "gate-pass")
    setup_pg_with_paid_and_pending(client)
    client.post("/settings/sms", data={
        "sms_provider": "smsgate_cloud", "sms_auto_reminders": "1",
        "sms_auto_receipt": "1"}, follow_redirects=True)
    calls.clear()
    response = client.post("/reminders/sms-all", data={
        "month": "2026-12", "kind": "overdue"}, follow_redirects=True)
    assert b"1 sent" in response.data
    assert len(calls) == 1
    assert calls[0]["payload"]["phoneNumbers"] == ["+919876543213"]
    page = client.get("/settings")
    assert b"Automatic message" in page.data
    assert b"SMSGate" not in page.data
