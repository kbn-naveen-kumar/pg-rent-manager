"""Tests for PG Rent Manager core logic. Run: python -m pytest -q"""
import io
import os
import re
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import create_app  # noqa: E402
from utils import (normalise_identifier, payment_status, reminder_message,  # noqa: E402
                   reminder_recipients, validate_password, whatsapp_link)


@pytest.fixture(autouse=True)
def clear_sending_env(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD",
                "SMTP_FROM", "SMTP_USE_SSL", "SMTP_USE_TLS",
                "WHATSAPP_API_TOKEN", "WHATSAPP_PHONE_NUMBER_ID"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture()
def client(tmp_path):
    app = create_app(db_path=str(tmp_path / "test.db"), testing=True)
    with app.test_client() as test_client:
        yield test_client


def signup(client, owner_name="Naveen Kumar", pg_name="My PG",
           identifier="owner@email.com", password="Pass@123"):
    return client.post("/signup", data={
        "owner_name": owner_name, "pg_name": pg_name,
        "identifier": identifier, "password": password},
        follow_redirects=True)


# ----- validation rules -----
def test_password_needs_6_chars_and_special_character():
    assert validate_password("abc@") is not None          # too short
    assert validate_password("abcdef") is not None        # no special character
    assert validate_password("abc@123") is None           # valid


def test_identifier_accepts_email_or_indian_phone():
    assert normalise_identifier("Owner@Email.com") == "owner@email.com"
    assert normalise_identifier("+91 98765 43210") == "9876543210"
    assert normalise_identifier("12345") is None
    assert normalise_identifier("not-an-email") is None


# ----- account isolation / empty workspace -----
def test_new_account_starts_empty_without_demo_data(client):
    response = signup(client)
    assert b"Your PG page is empty" in response.data
    assert b"Sunrise" not in response.data
    assert b"Rahul Verma" not in response.data


def test_demo_is_separate_from_created_account(client):
    demo = client.get("/demo", follow_redirects=True)
    assert b"Sunrise PG" in demo.data
    assert b"Rahul Verma" in demo.data
    client.get("/logout")
    own = signup(client, identifier="9876543210")
    assert b"Rahul Verma" not in own.data


def test_signup_rejects_weak_password(client):
    response = signup(client, password="abcdef")
    assert b"special character" in response.data


def test_login_with_phone_number(client):
    signup(client, identifier="9876543210")
    client.get("/logout")
    response = client.post("/login", data={
        "identifier": "9876543210", "password": "Pass@123"},
        follow_redirects=True)
    assert b"Dashboard" in response.data


def test_owner_name_saved_shown_and_editable(client):
    response = signup(client, owner_name="Naveen Kumar")
    assert b"Owner: Naveen Kumar" in response.data      # dashboard header
    settings = client.get("/settings")
    assert b'Naveen Kumar' in settings.data
    client.post("/settings", data={
        "owner_name": "Naveen K", "pg_name": "My PG",
        "due_day": 6}, follow_redirects=True)
    dashboard = client.get("/dashboard")
    assert b"Owner: Naveen K" in dashboard.data


def test_signup_requires_owner_name(client):
    response = signup(client, owner_name="")
    assert b"owner name" in response.data


# ----- rooms, capacity, payments -----
def latest_id(client, table):
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    row = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()
    conn.close()
    return row[0]


def required_tenant_files():
    """Fresh Aadhaar Card + Passport Photo uploads (both mandatory)."""
    return {
        "aadhaar_card": (io.BytesIO(b"%PDF-1.4 aadhaar"), "aadhaar.pdf"),
        "passport_photo": (io.BytesIO(b"\xff\xd8\xff jpegdata"),
                           "passport.jpg")}


def post_new_tenant(client, data, **kwargs):
    """POST /tenants with the mandatory Aadhaar + Passport files added,
    unless the test supplies its own. Tests for the mandatory rule
    itself post directly without this helper."""
    merged = {**required_tenant_files(), **data}
    kwargs.setdefault("content_type", "multipart/form-data")
    return client.post("/tenants", data=merged, **kwargs)

def add_room_and_tenant(client, capacity=1):
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": capacity, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    return post_new_tenant(client, {
        "name": "Kiran Kumar", "phone": "9876543213", "room_id": room_id,
        "rent": 7000, "deposit": 7000, "joining_date": "2026-12-01"},
        follow_redirects=True)


def test_room_capacity_is_enforced(client):
    signup(client)
    add_room_and_tenant(client, capacity=1)
    response = post_new_tenant(client, {
        "name": "Second Person", "phone": "9876543214", "room_id": latest_id(client, "rooms"),
        "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    assert b"room is full" in response.data


def test_partial_payment_leaves_correct_balance(client):
    signup(client)
    add_room_and_tenant(client)
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"), "month": month, "amount": 2000})
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"5,000" in dashboard.data      # 7000 - 2000 balance
    assert b"partial" in dashboard.data


def test_full_payment_marks_paid(client):
    signup(client)
    add_room_and_tenant(client)
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"), "month": month, "amount": ""})
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"paid" in dashboard.data
    assert b"Mark paid" not in dashboard.data


# ----- reminder logic -----
def test_reminders_exclude_paid_and_include_overdue():
    rows = [
        {"name": "Paid Person", "balance": 0, "status": "paid"},
        {"name": "Late Person", "balance": 7000, "status": "overdue"},
        {"name": "Partial Person", "balance": 5000, "status": "partial"},
    ]
    overdue = reminder_recipients(rows, "overdue")
    names = [row["name"] for row in overdue]
    assert "Paid Person" not in names
    assert "Late Person" in names
    first = reminder_recipients(rows, "first")
    assert [row["name"] for row in first] == ["Late Person", "Partial Person"]


def test_reminder_message_exact_format_all_kinds():
    row = {"name": "Kiran Kumar", "balance": 7000, "status": "overdue"}
    core = ('This is from "Sunrise PG". This is a reminder that your rent '
            "for December 2026 is pending. "
            "Please pay as soon as possible. Thank you.")
    for kind in ("first", "day_before", "overdue"):
        message = reminder_message(row, "Sunrise PG", "2026-12", 6, kind)
        assert message.startswith(core)
        # Amount/due details only after "Thank you."
        assert message.index("Amount pending") > message.index("Thank you.")
        assert "Rs 7,000" in message and "UPI ID" not in message
        link = whatsapp_link("9876543213", message)
        assert link.startswith("https://wa.me/919876543213?text=")
        assert "December%202026" in link


def test_payment_status_overdue_after_due_day():
    status = payment_status(7000, 0, "2026-12", 6, today=date(2026, 12, 7))
    assert status == "overdue"
    status = payment_status(7000, 0, "2026-12", 6, today=date(2026, 12, 1))
    assert status == "pending"


# ----- smoke test -----
def test_welcome_page_loads(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"Create account" in response.data
    assert b"Owner name" in response.data
    assert b"Explore demo PG" in response.data


# ----- payment history popup + tenant contact options -----
def test_new_tenant_payment_history_popup_empty_and_closable(client):
    signup(client)
    add_room_and_tenant(client)  # newly added tenant, no payments yet
    page = client.get("/tenants")
    assert b"Payment history" in page.data
    assert b"No payments yet" in page.data
    assert b"Kiran Kumar" in page.data
    # Close button, X button and backdrop hooks must all be present.
    assert page.data.count(b"data-close-history") >= 2
    assert b"modal-backdrop" in page.data
    js = client.get("/static/app.js")
    assert b"Escape" in js.data
    assert b"modal-backdrop" in js.data
    assert b"data-close-history" in js.data


def test_tenant_not_on_whatsapp_gets_sms_call_copy(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "No WhatsApp Person", "phone": "9876543213",
        # phone_on_whatsapp checkbox left unticked
        "whatsapp_phone": "",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    tenants_page = client.get("/tenants")
    assert b"Not on WhatsApp" in tenants_page.data
    assert b"Tenant email (optional)" in tenants_page.data
    month = date.today().strftime("%Y-%m")
    reminders = client.get(f"/reminders?kind=first&month={month}")
    assert b"not on WhatsApp" in reminders.data
    assert b"Send on WhatsApp" not in reminders.data
    assert b"sms:+919876543213" in reminders.data
    assert b"tel:+919876543213" in reminders.data
    assert b"Copy message" in reminders.data
    # No tenant email was added, so no mailto button.
    assert b"mailto:" not in reminders.data
    assert "✉️ Send by email".encode() not in reminders.data


def test_separate_whatsapp_number_is_used(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Two Numbers", "phone": "9876543213",
        "whatsapp_phone": "9876543299",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    reminders = client.get(f"/reminders?kind=first&month={month}")
    assert b"wa.me/919876543299" in reminders.data   # separate WhatsApp no.
    assert b"sms:+919876543213" not in reminders.data  # SMS only if no WhatsApp


def test_contact_link_helpers():
    from utils import sms_link, tel_link, whatsapp_number_for
    assert whatsapp_number_for({"phone": "9876543213",
                                "phone_on_whatsapp": 1,
                                "whatsapp_phone": ""}) == "919876543213"
    assert whatsapp_number_for({"phone": "9876543213",
                                "phone_on_whatsapp": 0,
                                "whatsapp_phone": ""}) == ""
    assert sms_link("9876543213", "hi there").startswith(
        "sms:+919876543213?&body=hi%20there")
    assert tel_link("9876543213") == "tel:+919876543213"
    from utils import email_link, normalise_email
    assert normalise_email(" Tenant@Email.com ") == "tenant@email.com"
    assert normalise_email("") == ""
    assert normalise_email("not-an-email") is None
    assert email_link("tenant@email.com", "Rent receipt", "Paid Rs 7,000").startswith(
        "mailto:tenant@email.com?subject=Rent%20receipt&body=")


# ----- receipt sending after mark paid -----
def test_mark_paid_opens_receipt_ready_to_send(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Kiran Kumar", "phone": "9876543213",
        "phone_on_whatsapp": "1", "whatsapp_phone": "",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    response = client.post("/pay", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "amount": 2000, "method": "UPI", "reference": "TXN1"},
        follow_redirects=True)
    assert b"Receipt is ready now" in response.data
    assert b"Rent Receipt" in response.data
    assert b"Owner: Naveen Kumar" in response.data
    # Shown in the prominent page summary and inside the receipt text.
    assert response.data.count(b"Amount paid: Rs 2,000") >= 2
    assert response.data.count(b"Balance pending: Rs 5,000") >= 2
    assert b"Receipt No: 001" in response.data
    # Receipt panel: ONE Send receipt on WhatsApp button + Done.
    # It opens the tenant's wa.me chat with receipt text ready.
    assert b"Send receipt on WhatsApp" in response.data
    assert b"Share receipt PDF" not in response.data
    assert b"data-share-receipt-pdf" not in response.data
    assert b"WhatsApp opens ready. Press Send in WhatsApp." in response.data
    assert b"wa.me/919876543213?text=" in response.data
    assert b"Receipt%20No%3A%20001" in response.data
    assert b"Send receipt directly" not in response.data
    assert b"after 5 minutes" not in response.data
    assert b"data-countdown" not in response.data
    for gone in (b"Open WhatsApp", b"Download PDF", b"Share PDF instead",
                 b"Copy receipt", b"Send by email",
                 b"Download receipt PDF", b"mailto:"):
        assert gone not in response.data, gone
    assert b">Done</a>" in response.data
    # Resend from payment history
    history = client.get("/payments")
    assert b"Receipt / resend" in history.data
    tenants_page = client.get("/tenants")
    assert b"Receipt / resend" in tenants_page.data


def test_receipt_sms_when_tenant_not_on_whatsapp(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "No WhatsApp", "phone": "9876543213",
        "whatsapp_phone": "",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    response = client.post("/pay", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "amount": ""}, follow_redirects=True)
    assert b"Receipt is ready now" in response.data
    assert b"Not on WhatsApp" in response.data
    assert b"Send receipt on WhatsApp" not in response.data
    assert b"Share receipt PDF" not in response.data
    assert b"wa.me/" not in response.data
    for gone in (b"Send SMS", b">Call</a>", b"Copy receipt",
                 b"Download receipt PDF", b"Send by email"):
        assert gone not in response.data, gone
    assert b"Balance pending: Rs 0" in response.data


# ----- remove / edit options (mistake correction) -----
def test_remove_tenant_end_to_end_bed_freed_and_persists(client):
    """Regression: Remove tenant button must actually remove the tenant."""
    signup(client)
    add_room_and_tenant(client, capacity=1)
    tenant_id = latest_id(client, "tenants")
    room_id = latest_id(client, "rooms")
    page = client.get("/tenants")
    assert b"Remove tenant" in page.data
    assert b"Remove Kiran Kumar from Room 101?" in page.data  # confirm names tenant
    response = client.post(f"/tenants/{tenant_id}/vacate", follow_redirects=True)
    assert b"Tenant removed: Kiran Kumar from Room 101" in response.data
    dashboard = client.get("/dashboard")
    assert b"Kiran Kumar" not in dashboard.data          # gone from totals/list
    assert b"<strong>0 / 1</strong>" in dashboard.data  # bed freed (Beds tile)
    tenants_page = client.get("/tenants")
    assert b"Removed / vacated tenants" in tenants_page.data
    assert b"Add back" in tenants_page.data
    # Bed is really free: a new tenant can take the same single bed.
    added = post_new_tenant(client, {
        "name": "New Person", "phone": "9876543214", "room_id": room_id,
        "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    assert b"New Person added" in added.data
    # Persists across logout/login.
    client.get("/logout")
    client.post("/login", data={"identifier": "owner@email.com",
                                "password": "Pass@123"}, follow_redirects=True)
    dashboard = client.get("/dashboard")
    assert b"New Person" in dashboard.data
    assert b"Kiran Kumar" not in dashboard.data


def test_remove_tenant_keeps_payment_history_and_can_add_back(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    tenant_id = latest_id(client, "tenants")
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": tenant_id, "month": month,
                              "amount": ""}, follow_redirects=True)
    client.post(f"/tenants/{tenant_id}/vacate", follow_redirects=True)
    payments_page = client.get("/payments")
    assert b"Kiran Kumar" in payments_page.data          # history kept
    tenants_page = client.get("/tenants")
    assert b"Payment history" in tenants_page.data
    restored = client.post(f"/tenants/{tenant_id}/restore",
                           follow_redirects=True)
    assert b"Tenant added back: Kiran Kumar" in restored.data
    assert b"Kiran Kumar" in client.get("/dashboard").data


def test_edit_tenant_corrects_wrong_room_and_rent(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    tenant_id = latest_id(client, "tenants")
    client.post("/rooms", data={"name": "Room 202", "floor": "2nd",
                                "capacity": 2, "default_rent": 9000})
    response = client.post(f"/tenants/{tenant_id}/edit", data={
        "name": "Kiran Kumar", "room_id": latest_id(client, "rooms"),
        "rent": 9000, "deposit": 9000, "joining_date": "2026-12-01",
        "phone": "9876543213", "phone_on_whatsapp": "1",
        "whatsapp_phone": ""}, follow_redirects=True)
    assert b"Tenant updated: Kiran Kumar (Room 202)" in response.data
    dashboard = client.get("/dashboard")
    assert b"Room 202" in dashboard.data and b"9,000" in dashboard.data


def test_remove_room_blocked_with_tenants_then_allowed_when_empty(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    room_id, tenant_id = latest_id(client, "rooms"), latest_id(client, "tenants")
    rooms_page = client.get("/rooms")
    assert b"Remove room" in rooms_page.data and b"Edit room" in rooms_page.data
    assert b"Remove Room 101?" in rooms_page.data        # confirm names room
    blocked = client.post(f"/rooms/{room_id}/delete", follow_redirects=True)
    assert b"Cannot remove Room 101" in blocked.data
    assert b"Kiran Kumar" in blocked.data
    assert b"Remove or move them" in blocked.data
    client.post(f"/tenants/{tenant_id}/vacate", follow_redirects=True)
    removed = client.post(f"/rooms/{room_id}/delete", follow_redirects=True)
    assert b"Room removed: Room 101" in removed.data
    assert b"No rooms yet" in removed.data


def test_edit_room_and_capacity_floor(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    room_id = latest_id(client, "rooms")
    edited = client.post(f"/rooms/{room_id}/edit", data={
        "name": "Room 101A", "floor": "1st floor", "capacity": 3,
        "default_rent": 7500}, follow_redirects=True)
    assert b"Room updated: Room 101A" in edited.data
    # Beds cannot go below tenants already living there (1 tenant).
    post_new_tenant(client, {
        "name": "Second", "phone": "9876543214", "room_id": room_id,
        "rent": 7500, "deposit": 0, "joining_date": "2026-12-01"})
    blocked = client.post(f"/rooms/{room_id}/edit", data={
        "name": "Room 101A", "floor": "1st", "capacity": 1,
        "default_rent": 7500}, follow_redirects=True)
    assert b"beds cannot be less than 2" in blocked.data


def test_remove_payment_label_confirm_and_balance_back(client):
    signup(client)
    add_room_and_tenant(client)
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"),
                              "month": month, "amount": ""},
                follow_redirects=True)
    payments_page = client.get("/payments")
    assert b"Remove payment" in payments_page.data
    assert b"Remove this payment of Rs 7,000 from Kiran Kumar" in payments_page.data
    removed = client.post(
        f"/payments/{latest_id(client, 'payments')}/undo",
        follow_redirects=True)
    assert b"Payment removed: Rs 7,000 from Kiran Kumar" in removed.data
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Mark paid" in dashboard.data                # pending again


def test_clear_all_data_keeps_account_and_demo_reset(client):
    signup(client)
    add_room_and_tenant(client)
    settings = client.get("/settings")
    assert b"Remove all my rooms, tenants and payments" in settings.data
    assert b"Remove ALL rooms, tenants and payments from My PG?" in settings.data
    cleared = client.post("/settings/clear-data", follow_redirects=True)
    assert b"All rooms, tenants and payments removed from My PG" in cleared.data
    assert b"Your PG page is empty" in cleared.data
    assert b"Owner: Naveen Kumar" in cleared.data        # account stays
    client.get("/logout")
    client.get("/demo", follow_redirects=True)
    demo_settings = client.get("/settings")
    assert b"Remove demo data and reset demo" in demo_settings.data
    client.post("/rooms", data={"name": "Wrong Room", "floor": "",
                                "capacity": 1, "default_rent": 1})
    reset = client.post("/settings/clear-data", follow_redirects=True)
    assert b"fresh demo data" in reset.data
    assert b"Wrong Room" not in client.get("/rooms").data
    assert b"Rahul Verma" in reset.data                  # demo reseeded


def test_confirm_dialog_js_present(client):
    js = client.get("/static/app.js")
    assert b"data-confirm" in js.data
    assert b"window.confirm" in js.data
    assert b"preventDefault" in js.data


# ----- manual WhatsApp receipt + optional email (no scheduling) -----
def pay_and_get_payment_id(client):
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"),
                              "month": month, "amount": ""},
                follow_redirects=True)
    return latest_id(client, "payments")


def email_status(client, payment_id):
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    row = conn.execute(
        "SELECT email_status, email_sent_at, email_note "
        "FROM payments WHERE id = ?", (payment_id,)).fetchone()
    conn.close()
    return row


def configure_smtp(monkeypatch):
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_PORT", "587")
    monkeypatch.setenv("SMTP_USER", "owner@pg.example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "app-password-from-env")
    monkeypatch.setenv("SMTP_FROM", "owner@pg.example.com")


def fake_smtp(monkeypatch, sent, fail=False):
    import app as app_module

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            sent.append({"host": host, "port": port})
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def starttls(self, context=None):
            sent[-1]["starttls"] = True
        def login(self, user, password):
            sent[-1]["login"] = (user, password)
        def send_message(self, message, from_addr=None, to_addrs=None):
            if fail:
                raise OSError("SMTP down")
            sent[-1].update({
                "from": from_addr, "to": to_addrs,
                "subject": message["Subject"],
                "body": message.get_content()})

    monkeypatch.setattr(app_module.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(app_module.smtplib, "SMTP_SSL", FakeSMTP)
    return FakeSMTP


def test_receipt_ready_immediately_manual_whatsapp_no_schedule(client):
    signup(client)
    add_room_and_tenant(client)  # phone not ticked as WhatsApp in helper
    payment_id = pay_and_get_payment_id(client)
    page = client.get(f"/payments/{payment_id}/receipt-send")
    assert b"Receipt number: 001" in page.data
    assert b"Amount paid: Rs 7,000" in page.data
    assert b"after 5 minutes" not in page.data
    assert b"data-countdown" not in page.data
    assert b"Cancel receipt" not in page.data
    assert b"Send scheduled receipt" not in page.data
    # Old direct/scheduled routes are gone.
    assert client.post(
        f"/payments/{payment_id}/receipt-send-direct").status_code == 404
    assert client.post(
        f"/payments/{payment_id}/receipt-send-now").status_code == 404
    assert client.post(
        f"/payments/{payment_id}/receipt-cancel").status_code == 404
    assert not hasattr(client.application, "process_due_receipts")


def test_tenant_email_optional_validated_and_editable(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    bad = post_new_tenant(client, {
        "name": "Bad Email", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "not-an-email",
        "room_id": room_id, "rent": 7000, "deposit": 0,
        "joining_date": "2026-12-01"}, follow_redirects=True)
    assert b"Tenant email is not valid" in bad.data
    assert b"Bad Email added" not in bad.data
    post_new_tenant(client, {
        "name": "Email Person", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "Tenant@Email.com",
        "room_id": room_id, "rent": 7000, "deposit": 0,
        "joining_date": "2026-12-01"}, follow_redirects=True)
    page = client.get("/tenants")
    assert b"tenant@email.com" in page.data
    tenant_id = latest_id(client, "tenants")
    # Edit can change/clear email (documents already exist).
    client.post(f"/tenants/{tenant_id}/edit", data={
        "name": "Email Person", "room_id": room_id, "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01",
        "phone": "9876543213", "same_whatsapp_as_phone": "1",
        "email": "new@email.com"}, follow_redirects=True)
    assert b"new@email.com" in client.get("/tenants").data


def test_receipt_email_mailto_fallback_not_sent_without_smtp(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Email Person", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "tenant@email.com",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)
    status, sent_at, note = email_status(client, payment_id)
    assert status == "ready" and sent_at == ""
    assert "not sent automatically" in note
    page = client.get(f"/payments/{payment_id}/receipt-send")
    assert b"Send receipt on WhatsApp" in page.data
    assert b"wa.me/919876543213?text=" in page.data
    assert b"Send by email" not in page.data
    assert b"mailto:" not in page.data
    assert b"Email sent automatically" not in page.data
    settings = client.get("/settings")
    assert b"WhatsApp: manual button" in settings.data
    assert b"Email (SMTP): Not configured" in settings.data
    assert b"SMTP_HOST" in settings.data
    assert b"WHATSAPP_API_TOKEN" not in settings.data


def test_receipt_email_sent_automatically_with_smtp(client, monkeypatch):
    sent = []
    configure_smtp(monkeypatch)
    fake_smtp(monkeypatch, sent)
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Email Person", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "tenant@email.com",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)
    status, sent_at, note = email_status(client, payment_id)
    assert status == "sent" and sent_at
    assert "Email sent automatically to tenant@email.com" in note
    assert sent[0]["host"] == "smtp.example.com"
    assert sent[0]["starttls"] is True
    assert sent[0]["to"] == ["tenant@email.com"]
    assert "Rent Receipt 001" in sent[0]["subject"]
    assert "Amount paid: Rs 7,000" in sent[0]["body"]
    assert "Balance pending: Rs 0" in sent[0]["body"]
    page = client.get(f"/payments/{payment_id}/receipt-send")
    assert b"Email sent to tenant@email.com" in page.data
    assert b"Send receipt on WhatsApp" in page.data
    assert b"Send by email" not in page.data
    settings = client.get("/settings")
    assert b"Email (SMTP): Configured" in settings.data
    assert b"app-password-from-env" not in settings.data


def test_receipt_email_smtp_failure_never_fakes_sent(client, monkeypatch):
    sent = []
    configure_smtp(monkeypatch)
    fake_smtp(monkeypatch, sent, fail=True)
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Email Person", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "tenant@email.com",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)
    status, sent_at, note = email_status(client, payment_id)
    assert status == "failed" and sent_at == ""
    assert "Email was not sent" in note
    page = client.get(f"/payments/{payment_id}/receipt-send")
    assert b"Email sent automatically" not in page.data
    assert b"Send by email" not in page.data
    assert b"Send receipt on WhatsApp" in page.data


def _receipt_numbers_in_db(client):
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    # Created-account payments only (demo payments share the test DB).
    rows = conn.execute(
        """SELECT p.id, p.receipt_number FROM payments p
           JOIN accounts a ON a.id = p.account_id
           WHERE a.is_demo = 0 ORDER BY p.id""").fetchall()
    conn.close()
    return rows


def test_receipt_numbers_start_001_sequential_never_reused(client):
    from utils import format_receipt_number
    assert format_receipt_number(1) == "001"
    assert format_receipt_number(42) == "042"
    assert format_receipt_number(1000) == "1000"
    signup(client)
    add_room_and_tenant(client)
    tenant_id = latest_id(client, "tenants")
    month = date.today().strftime("%Y-%m")

    def pay_partial():
        return client.post(
            "/pay", data={"tenant_id": tenant_id, "month": month,
                          "amount": 1000}, follow_redirects=True)

    # First receipts are 001, 002, 003 - shown on the receipt page
    # and inside the receipt text itself.
    for expected in (b"001", b"002", b"003"):
        page = pay_partial()
        assert b"Receipt number: " + expected in page.data
        assert b"Receipt No: " + expected in page.data
    assert [n for _id, n in _receipt_numbers_in_db(client)] == [1, 2, 3]
    # Payment history shows the stored numbers.
    history = client.get("/payments")
    for expected in (b"<strong>001</strong>", b"<strong>002</strong>",
                     b"<strong>003</strong>"):
        assert expected in history.data
    # Removing/undoing receipt 002 never frees its number: the next
    # payment is 004, not 002 again.
    second_payment_id = _receipt_numbers_in_db(client)[1][0]
    client.post(f"/payments/{second_payment_id}/undo",
                follow_redirects=True)
    page = pay_partial()
    assert b"Receipt number: 004" in page.data
    assert [n for _id, n in _receipt_numbers_in_db(client)] == [1, 3, 4]


def test_receipt_numbers_are_per_account(client):
    signup(client)
    add_room_and_tenant(client)
    pay_and_get_payment_id(client)
    assert _receipt_numbers_in_db(client)[-1][1] == 1
    # A different PG/account starts again from 001.
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    add_room_and_tenant(client)
    page = client.post(
        "/pay", data={"tenant_id": latest_id(client, "tenants"),
                      "month": date.today().strftime("%Y-%m"),
                      "amount": ""}, follow_redirects=True)
    assert b"Receipt number: 001" in page.data


def test_demo_receipts_numbered_chronologically_from_001(client):
    client.get("/demo", follow_redirects=True)
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    rows = conn.execute(
        """SELECT t.name, p.receipt_number FROM payments p
           JOIN tenants t ON t.id = p.tenant_id
           JOIN accounts a ON a.id = p.account_id
           WHERE a.is_demo = 1
           ORDER BY p.paid_on, p.created_at, p.id""").fetchall()
    counter = conn.execute(
        "SELECT next_receipt_number FROM accounts WHERE is_demo = 1"
    ).fetchone()[0]
    conn.close()
    assert [n for _name, n in rows] == list(range(1, len(rows) + 1))
    assert rows[0] == ("Rahul Verma", 1)
    assert counter == len(rows) + 1
    history = client.get("/payments")
    assert b"<strong>001</strong>" in history.data


def test_legacy_payments_backfilled_chronologically(tmp_path):
    # Payments recorded before receipt numbers existed (NULL) are
    # numbered in chronological order when the database is opened,
    # and the counter is left past the highest number.
    from database import connect, init_db
    db_path = str(tmp_path / "legacy.db")
    init_db(db_path)
    conn = connect(db_path)
    account_id = conn.execute(
        """INSERT INTO accounts (pg_name, identifier, password_hash)
           VALUES ('Legacy PG', 'legacy@email.com', 'x')""").lastrowid
    room_id = conn.execute(
        "INSERT INTO rooms (account_id, name) VALUES (?, 'Room 101')",
        (account_id,)).lastrowid
    tenant_id = conn.execute(
        """INSERT INTO tenants (account_id, room_id, name, rent)
           VALUES (?, ?, 'Legacy Tenant', 7000)""",
        (account_id, room_id)).lastrowid
    # Insert the later payment first: numbering follows paid_on.
    conn.execute(
        """INSERT INTO payments (account_id, tenant_id, month, amount,
                                 paid_on) VALUES (?, ?, '2026-12', 7000,
                                 '2026-12-05')""", (account_id, tenant_id))
    conn.execute(
        """INSERT INTO payments (account_id, tenant_id, month, amount,
                                 paid_on) VALUES (?, ?, '2026-11', 7000,
                                 '2026-11-05')""", (account_id, tenant_id))
    conn.commit()
    conn.close()
    init_db(db_path)
    conn = connect(db_path)
    rows = conn.execute(
        """SELECT month, receipt_number FROM payments
           ORDER BY receipt_number""").fetchall()
    counter = conn.execute(
        "SELECT next_receipt_number FROM accounts WHERE id = ?",
        (account_id,)).fetchone()[0]
    conn.close()
    assert [(r["month"], r["receipt_number"]) for r in rows] == [
        ("2026-11", 1), ("2026-12", 2)]
    assert counter == 3


# ----- SMS fallback link + 10-digit phone limit (Naveen's bug report) -----
def test_sms_href_is_fully_url_encoded():
    from utils import sms_link
    message = 'This is from "Sunrise PG". Rent & dues: Rs 7,000?\nThank you.'
    sms = sms_link("9876543213", message)
    assert sms.startswith("sms:+919876543213?&body=")
    assert "%22Sunrise%20PG%22" in sms        # quotes encoded
    assert "%26" in sms                        # & encoded, cannot break href
    assert "%0A" in sms                        # newline encoded
    assert " " not in sms and '"' not in sms
    # Bad numbers produce no broken link at all (Copy fallback is shown).
    assert sms_link("12345", message) == ""
    assert sms_link("987654321099", message) == ""


def test_phone_must_be_exactly_10_digits_starting_6_to_9():
    from utils import normalise_phone
    assert normalise_phone("9876543210") == "9876543210"
    assert normalise_phone("+91 98765 43210") == "9876543210"
    assert normalise_phone("919876543210") == "9876543210"
    assert normalise_phone("98765432109") is None     # 11 digits
    assert normalise_phone("987654321") is None       # 9 digits
    assert normalise_phone("1234567890") is None      # must start 6-9
    assert normalise_identifier("98765432109") is None
    assert normalise_identifier("owner@email.com") == "owner@email.com"


def test_tenant_phone_over_10_digits_is_rejected(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    response = post_new_tenant(client, {
        "name": "Long Number", "phone": "98765432109",
        "whatsapp_phone": "",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    assert b"exactly 10 digits" in response.data
    assert b"Long Number" not in client.get("/tenants").data


def test_phone_fields_limit_to_10_digits_in_browser(client):
    welcome = client.get("/")
    # Create account + Login identifier fields use the phone limiter,
    # with the 10-digit hint; emails in the same field are not truncated.
    assert welcome.data.count(b"data-identifier autocomplete") == 2
    assert b"10-digit mobile number" in welcome.data
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    tenants_page = client.get("/tenants")
    assert b'data-phone10' in tenants_page.data
    assert b'maxlength="10"' in tenants_page.data
    assert b'inputmode="numeric"' in tenants_page.data
    js = client.get("/static/app.js")
    assert b"slice(0, 10)" in js.data
    assert b"data-identifier" in js.data


def test_sms_fallback_note_and_copy_shown(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "No WhatsApp Person", "phone": "9876543213",
        "whatsapp_phone": "",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"}, follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    reminders = client.get(f"/reminders?kind=first&month={month}")
    assert b"How reminders work" not in reminders.data
    assert b"Send SMS not opening?" not in reminders.data
    assert b"Copy message" in reminders.data
    assert b'href="sms:+919876543213?&amp;body=' in reminders.data
    assert b"mailto:" not in reminders.data
    assert "✉️ Send by email".encode() not in reminders.data


def _add_tenant(client, name, phone, whatsapp=True, email=""):
    data = {"name": name, "phone": phone, "whatsapp_phone": "",
            "email": email,
            "room_id": latest_id(client, "rooms"),
            "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"}
    if whatsapp:
        data["phone_on_whatsapp"] = "1"
    return post_new_tenant(client, data, follow_redirects=True)


def test_send_reminder_manual_whatsapp_only(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    _add_tenant(client, "WhatsApp Person", "9876543213")
    month = date.today().strftime("%Y-%m")
    centre = client.get(f"/reminders?kind=first&month={month}")
    assert b"How reminders work" not in centre.data
    assert b"Paid tenants are never reminded" not in centre.data
    assert b"Send reminder on WhatsApp" in centre.data
    assert b"Prepare reminders for all pending" in centre.data
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"How reminders work" not in dashboard.data
    assert b"Open Reminder Centre" not in dashboard.data
    assert b"mailto:" not in centre.data
    response = client.post("/reminders/send", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "kind": "first"}, follow_redirects=True)
    assert b"WhatsApp: ready" in response.data
    assert b"wa.me/919876543213" in response.data
    assert b"Copy message" in response.data
    # No tenant email: honest missing status, no mailto.
    assert b"Email: missing" in response.data
    assert b"No tenant email added" in response.data
    assert b"mailto:" not in response.data
    assert b"WhatsApp: sent" not in response.data


def test_send_reminder_sms_fallback_when_no_whatsapp(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    _add_tenant(client, "Sms Person", "9876543213", whatsapp=False)
    _add_tenant(client, "WhatsApp Person", "9876543214", whatsapp=True)
    month = date.today().strftime("%Y-%m")
    response = client.post("/reminders/send-all", data={
        "month": month, "kind": "first"}, follow_redirects=True)
    assert b"SMS: ready" in response.data
    assert b"sms:+919876543213" in response.data
    assert b"WhatsApp: ready" in response.data
    assert b"wa.me/919876543214" in response.data
    assert b"Email: missing" in response.data
    assert b"mailto:" not in response.data


def test_reminder_email_mailto_and_smtp_auto_send(client, monkeypatch):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    _add_tenant(client, "Email Person", "9876543213",
                email="tenant@email.com")
    month = date.today().strftime("%Y-%m")
    centre = client.get(f"/reminders?kind=first&month={month}")
    assert b"Send reminder on WhatsApp" in centre.data
    assert b"wa.me/919876543213" in centre.data
    assert b"Send by email" in centre.data
    assert b"mailto:tenant@email.com" in centre.data
    # Without SMTP, preparing reminder does not fake email sent.
    response = client.post("/reminders/send", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "kind": "first"}, follow_redirects=True)
    assert b"WhatsApp: ready" in response.data
    assert b"Email: ready" in response.data
    assert b"not sent automatically" in response.data
    # With SMTP configured, email sends automatically; WhatsApp manual.
    sent = []
    configure_smtp(monkeypatch)
    fake_smtp(monkeypatch, sent)
    response = client.post("/reminders/send", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "kind": "first"}, follow_redirects=True)
    assert b"WhatsApp: ready" in response.data
    assert b"WhatsApp: sent" not in response.data
    assert b"Email: sent" in response.data
    assert sent[0]["to"] == ["tenant@email.com"]
    assert "Rent reminder" in sent[0]["subject"]
    assert "rent for" in sent[0]["body"]


def test_phone_remind_all_queue_resume_skip_next_done(client, monkeypatch):
    signup(client)
    # Create Room 102 first: queue must still sort Room 101 first.
    client.post("/rooms", data={"name": "Room 102", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    _add_tenant(client, "Zed Tenant", "9876543214")
    zed_id = latest_id(client, "tenants")
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    _add_tenant(client, "Arun Tenant", "9876543213",
                email="arun@email.com")
    arun_id = latest_id(client, "tenants")
    _add_tenant(client, "Paid Tenant", "9876543215")
    paid_id = latest_id(client, "tenants")
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": paid_id, "month": month,
                              "amount": ""})

    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Remind All (2)" in dashboard.data
    centre = client.get(f"/reminders?kind=first&month={month}")
    assert b"Remind All (2)" in centre.data

    queue = client.get(f"/reminders/queue?month={month}&kind=first")
    assert b"1 of 2" in queue.data
    assert b"Arun Tenant" in queue.data
    assert b"Room 101" in queue.data
    assert b"Rs 7,000" in queue.data
    assert b"wa.me/919876543213" in queue.data
    assert b"Hi%20Arun%20Tenant%20%28Room%20101%29" in queue.data
    assert b"mailto:arun@email.com" in queue.data
    assert b"Paid Tenant" not in queue.data
    assert queue.data.index(b"Arun Tenant") < queue.data.index(b"Zed Tenant")
    # Leaving and returning resumes at the same tenant.
    resumed = client.get(f"/reminders/queue?month={month}&kind=first")
    assert b"1 of 2" in resumed.data
    assert b"Arun Tenant" in resumed.data

    # SMTP email sends for current tenant without advancing queue.
    sent = []
    configure_smtp(monkeypatch)
    fake_smtp(monkeypatch, sent)
    emailed = client.post("/reminders/queue/action", data={
        "month": month, "kind": "first", "tenant_id": arun_id,
        "action": "email"}, follow_redirects=True)
    assert b"1 of 2" in emailed.data
    assert sent[0]["to"] == ["arun@email.com"]
    assert "Hi Arun Tenant (Room 101)" in sent[0]["body"]

    skipped = client.post("/reminders/queue/action", data={
        "month": month, "kind": "first", "tenant_id": arun_id,
        "action": "skip"}, follow_redirects=True)
    assert b"2 of 2" in skipped.data
    assert b"Zed Tenant" in skipped.data
    assert b"Room 102" in skipped.data
    assert b"mailto:" not in skipped.data
    resumed = client.get(f"/reminders/queue?month={month}&kind=first")
    assert b"2 of 2" in resumed.data
    assert b"Zed Tenant" in resumed.data

    complete = client.post("/reminders/queue/action", data={
        "month": month, "kind": "first", "tenant_id": zed_id,
        "action": "next"}, follow_redirects=True)
    assert b"All reminders done" in complete.data
    assert b"Reminded" in complete.data
    assert b"Skipped" in complete.data

    restarted = client.post("/reminders/queue/action", data={
        "month": month, "kind": "first", "action": "restart"},
        follow_redirects=True)
    assert b"1 of 2" in restarted.data
    done = client.post("/reminders/queue/action", data={
        "month": month, "kind": "first", "tenant_id": arun_id,
        "action": "done"}, follow_redirects=True)
    assert b"2 of 2" in done.data
    assert b"Zed Tenant" in done.data



# ----- languages: English / Hindi / Kannada / Telugu / Tamil -----
def test_language_switcher_translates_and_persists(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "capacity": 4,
                                "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Rahul Verma", "phone": "9876543210",
        "phone_on_whatsapp": "1", "room_id": latest_id(client, "rooms"),
        "rent": 7000})
    expected = {
        "hi": "डैशबोर्ड", "kn": "ಡ್ಯಾಶ್‌ಬೋರ್ಡ್",
        "te": "డాష్‌బోర్డ్", "ta": "டாஷ்போர்டு", "en": "Dashboard",
    }
    for code, word in expected.items():
        client.post("/language", data={"language": code})
        page = client.get("/dashboard")
        assert word.encode() in page.data
        assert b"Rahul Verma" in page.data  # names never translated
    # Choice survives logout/login (saved on the account).
    client.post("/language", data={"language": "kn"})
    client.get("/logout")
    client.post("/login", data={"identifier": "owner@email.com",
                                "password": "Pass@123"},
                follow_redirects=True)
    assert "ಡ್ಯಾಶ್‌ಬೋರ್ಡ್".encode() in client.get("/dashboard").data
    # Invalid language falls back to English.
    client.post("/language", data={"language": "xx"})
    assert b"Dashboard" in client.get("/dashboard").data


def test_reminder_and_receipt_messages_follow_language():
    from utils import receipt_message
    for lang, marker in [("hi", "किराया बाकी है"), ("kn", "ಬಾಡಿಗೆ ಬಾಕಿ ಇದೆ"),
                         ("te", "అద్దె బాకీ ఉందని"), ("ta", "வாடகை"),
                         ("en", "rent for December 2026 is pending")]:
        message = reminder_message({"balance": 7000}, "Sunrise PG",
                                   "2026-12", 6, "overdue", lang=lang)
        assert marker in message
        assert "Sunrise PG" in message  # PG name unchanged
    receipt = receipt_message("Sunrise PG", "Naveen", "Rahul", "Room 101",
                              "2026-12", 7000, 0, "2026-12-05", "UPI", "",
                              "PG-1", lang="kn")
    assert "ಬಾಡಿಗೆ ರಶೀದಿ" in receipt
    assert "Rahul" in receipt


def test_all_languages_have_same_translation_keys():
    from translations import TRANSLATIONS
    english = set(TRANSLATIONS["en"])
    for lang in ("hi", "kn", "te", "ta"):
        assert set(TRANSLATIONS[lang]) == english


# ----- tenant documents (inside Add/Edit tenant forms) -----
def _room_id(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "capacity": 4,
                                "default_rent": 7000})
    return latest_id(client, "rooms")


def _add_tenant_with_documents(client, room_id, documents):
    """documents: list of (field, bytes, filename) where field is
    aadhaar_card or passport_photo - the only two upload options."""
    data = {"name": "Rahul Verma", "phone": "9876543210",
            "same_whatsapp_as_phone": "1", "room_id": room_id, "rent": 7000}
    for field, payload, filename in documents:
        data[field] = (io.BytesIO(payload), filename)
    return client.post("/tenants", data=data,
                       content_type="multipart/form-data",
                       follow_redirects=True)


def test_documents_added_in_add_tenant_and_managed_in_edit(client):
    room_id = _room_id(client)
    pdf = b"%PDF-1.4 fake but magic bytes are right"
    response = _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", pdf, "aadhaar.pdf"),
        ("passport_photo", b"\xff\xd8\xff jpegdata", "photo.jpg")])
    # Both documents listed inside Edit tenant; no separate Documents
    # button or page entry anywhere on the tenants page.
    assert b"aadhaar.pdf" in response.data
    assert b"photo.jpg" in response.data
    assert b"Aadhaar Card" in response.data
    assert b"Passport Photo" in response.data
    assert b"Upload Aadhaar Card" in response.data
    assert b"Upload Passport Photo" in response.data
    # No generic document upload anymore.
    assert b"Tenant documents" not in response.data
    assert b"Agreement" not in response.data
    assert b"Add another document" not in response.data
    assert b'name="documents"' not in response.data
    assert b"/documents\"" not in response.data
    assert client.get("/tenants/1/documents").status_code == 404
    doc_ids = re.findall(rb"/documents/(\d+)/view", response.data)
    assert len(doc_ids) == 2
    views = [client.get(f"/documents/{d.decode()}/view") for d in doc_ids]
    assert all(v.status_code == 200 for v in views)
    assert pdf in [v.data for v in views]
    pdf_doc_id = doc_ids[[v.data for v in views].index(pdf)]
    download = client.get(f"/documents/{pdf_doc_id.decode()}/download")
    assert "attachment" in download.headers["Content-Disposition"]

    # Replace/add Passport Photo through Edit tenant.
    tenant_id = latest_id(client, "tenants")
    response = client.post(
        f"/tenants/{tenant_id}/edit",
        data={"name": "Rahul Verma", "room_id": room_id, "rent": 7000,
              "phone": "9876543210", "same_whatsapp_as_phone": "1",
              "passport_photo": (io.BytesIO(b"\xff\xd8\xff newphoto"),
                                 "passport2.jpg")},
        content_type="multipart/form-data", follow_redirects=True)
    assert b"passport2.jpg" in response.data

    # Delete from Edit tenant list.
    client.post(f"/documents/{pdf_doc_id.decode()}/delete",
                follow_redirects=True)
    page = client.get("/tenants")
    assert b"aadhaar.pdf" not in page.data
    assert b"passport2.jpg" in page.data
    assert client.get(
        f"/documents/{pdf_doc_id.decode()}/view").status_code == 404


def test_document_invalid_and_oversize_rejected_tenant_not_added(client):
    room_id = _room_id(client)
    for payload, name, marker in [
            (b"MZ exe", "virus.exe", b"Only image"),
            (b"not a pdf at all", "fake.pdf",
             b"does not look like a real image or PDF"),
            (b"%PDF" + b"0" * (20 * 1024 * 1024), "big.pdf",
             b"Aadhaar Card is too large. Maximum size is 20 MB")]:
        response = _add_tenant_with_documents(
            client, room_id, [("aadhaar_card", payload, name)])
        assert marker in response.data
    # Invalid document blocks the whole submit: no tenant created.
    assert b"Rahul Verma" not in client.get("/tenants").data
    assert b"Upload Aadhaar Card" in client.get("/tenants").data
    # Passport Photo must be an image, not a PDF.
    response = _add_tenant_with_documents(
        client, room_id,
        [("passport_photo", b"%PDF-1.4 not a photo", "photo.pdf")])
    assert b"Passport Photo must be an image" in response.data
    assert b"Rahul Verma" not in client.get("/tenants").data


def test_documents_isolated_between_accounts(client):
    room_id = _room_id(client)
    _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", b"%PDF-1.4 aadhaar", "aadhaar.pdf"),
        ("passport_photo", b"\xff\xd8\xff jpegdata", "photo.jpg")])
    page = client.get("/tenants")
    doc_id = re.search(rb"/documents/(\d+)/view", page.data).group(1)
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    assert client.get(f"/documents/{doc_id.decode()}/view").status_code == 404
    assert client.get(
        f"/documents/{doc_id.decode()}/download").status_code == 404
    client.post(f"/documents/{doc_id.decode()}/delete",
                follow_redirects=True)
    assert b"photo.jpg" not in client.get("/tenants").data
    client.get("/logout")
    client.post("/login", data={"identifier": "owner@email.com",
                                "password": "Pass@123"},
                follow_redirects=True)
    assert b"photo.jpg" in client.get("/tenants").data


def test_tenant_not_added_without_aadhaar_and_passport_photo(client):
    room_id = _room_id(client)
    # Add tenant form marks both uploads required, with the hint.
    page = client.get("/tenants")
    assert b"Aadhaar Card and Passport Photo are both required" in page.data
    assert re.search(rb'name="aadhaar_card" type="file" required',
                     page.data)
    assert re.search(rb'name="passport_photo" type="file" required',
                     page.data)
    # Neither file: blocked, error names both missing files.
    response = _add_tenant_with_documents(client, room_id, [])
    assert b"Tenant not added" in response.data
    assert b"Missing: Aadhaar Card, Passport Photo" in response.data
    # Only Aadhaar: blocked, error names the Passport Photo.
    response = _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", b"%PDF-1.4 aadhaar", "aadhaar.pdf")])
    assert b"Tenant not added" in response.data
    assert b"Missing: Passport Photo" in response.data
    # Only Passport Photo: blocked, error names the Aadhaar Card.
    response = _add_tenant_with_documents(client, room_id, [
        ("passport_photo", b"\xff\xd8\xff jpegdata", "photo.jpg")])
    assert b"Tenant not added" in response.data
    assert b"Missing: Aadhaar Card" in response.data
    # No tenant was created by any blocked submit.
    assert b"Rahul Verma" not in client.get("/tenants").data
    # Both files together: tenant is added.
    response = _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", b"%PDF-1.4 aadhaar", "aadhaar.pdf"),
        ("passport_photo", b"\xff\xd8\xff jpegdata", "photo.jpg")])
    assert b"Rahul Verma added" in response.data


def test_edit_tenant_requires_missing_aadhaar_or_passport_photo(client):
    room_id = _room_id(client)
    _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", b"%PDF-1.4 aadhaar", "aadhaar.pdf"),
        ("passport_photo", b"\xff\xd8\xff jpegdata", "photo.jpg")])
    tenant_id = latest_id(client, "tenants")

    def edit(name, files=None):
        data = {"name": name, "room_id": room_id, "rent": 7000,
                "phone": "9876543210", "same_whatsapp_as_phone": "1"}
        data.update(files or {})
        return client.post(f"/tenants/{tenant_id}/edit", data=data,
                           content_type="multipart/form-data",
                           follow_redirects=True)

    # Both files already stored: edit saves with no re-upload.
    response = edit("Rahul V")
    assert b"Tenant updated: Rahul V" in response.data

    def document_id(filename):
        page = client.get("/tenants").data.decode()
        match = re.search(
            r"/documents/(\d+)/view[^<]*</a>[^<]*" + re.escape(filename),
            page)
        if match is None:  # filename may sit before the view link
            match = re.search(
                re.escape(filename) + r".{0,300}?/documents/(\d+)/delete",
                page, re.S)
        assert match, filename
        return match.group(1)

    # Delete the Aadhaar Card: edit is now blocked until it is
    # uploaded again, and the name change is not saved.
    client.post(f"/documents/{document_id('aadhaar.pdf')}/delete",
                follow_redirects=True)
    response = edit("Blocked Name")
    assert b"Tenant not updated" in response.data
    assert b"Missing: Aadhaar Card" in response.data
    assert b"Blocked Name" not in client.get("/tenants").data
    # Uploading the missing Aadhaar Card lets the edit save.
    response = edit("Rahul Verma", {
        "aadhaar_card": (io.BytesIO(b"%PDF-1.4 aadhaar2"),
                         "aadhaar2.pdf")})
    assert b"Tenant updated: Rahul Verma" in response.data
    assert b"aadhaar2.pdf" in response.data

    # Same for the Passport Photo.
    client.post(f"/documents/{document_id('photo.jpg')}/delete",
                follow_redirects=True)
    response = edit("Blocked Again")
    assert b"Tenant not updated" in response.data
    assert b"Missing: Passport Photo" in response.data
    assert b"Blocked Again" not in client.get("/tenants").data
    response = edit("Rahul Verma", {
        "passport_photo": (io.BytesIO(b"\xff\xd8\xff newphoto"),
                           "photo2.jpg")})
    assert b"Tenant updated: Rahul Verma" in response.data
    assert b"photo2.jpg" in response.data


def test_required_document_labels_in_all_languages(client):
    from translations import TRANSLATIONS
    for lang in ("en", "hi", "kn", "te", "ta"):
        for key in ("required", "documents_required_hint",
                    "documents_already_uploaded_hint",
                    "tenant_not_added_documents_required",
                    "tenant_not_updated_documents_required",
                    "document_selected", "document_too_large"):
            assert TRANSLATIONS[lang][key], (lang, key)
    # Kannada label + hint render on the Add tenant form.
    _room_id(client)
    client.post("/language", data={"language": "kn"},
                follow_redirects=True)
    page = client.get("/tenants")
    assert "ಕಡ್ಡಾಯ".encode() in page.data
    assert "ಆಧಾರ್ ಕಾರ್ಡ್ ಮತ್ತು ಪಾಸ್".encode() in page.data


def test_document_selected_counts_immediately_and_20mb_limit(client):
    room_id = _room_id(client)
    page = client.get("/tenants")
    # Choosing a file is enough: status hook + tick message are in the
    # form, max is 20 MB, and there is no confusing Add-document button.
    assert page.data.count(b"data-document-input") >= 2
    assert page.data.count(b'data-max-bytes="20971520"') >= 2
    assert "✓ {label} selected".encode() in page.data
    assert b'data-document-label="Aadhaar Card"' in page.data
    assert "No extra Add click needed".encode() in page.data
    assert b"max 20 MB" in page.data
    assert b"Add Aadhaar Card" not in page.data
    assert b"Add Passport Photo" not in page.data
    js = client.get("/static/app.js").data
    assert b"data-document-input" in js
    assert b"document-selected" in js
    assert b"20971520" in js
    # >2 MB Aadhaar and exactly 20 MB Passport Photo are accepted and
    # tenant save recognises both selected files (no missing error).
    aadhaar = b"%PDF-1.4" + b"0" * (3 * 1024 * 1024)
    passport = b"\xff\xd8\xff" + b"0" * (20 * 1024 * 1024 - 3)
    response = _add_tenant_with_documents(client, room_id, [
        ("aadhaar_card", aadhaar, "aadhaar-3mb.pdf"),
        ("passport_photo", passport, "photo-20mb.jpg")])
    assert b"Rahul Verma added" in response.data
    assert b"Missing:" not in response.data
    assert b"aadhaar-3mb.pdf" in response.data
    assert b"photo-20mb.jpg" in response.data
    # Over 20 MB is rejected with the document named clearly.
    response = _add_tenant_with_documents(client, room_id, [
        ("passport_photo",
         b"\xff\xd8\xff" + b"0" * (20 * 1024 * 1024),
         "photo-too-big.jpg")])
    assert b"Passport Photo is too large. Maximum size is 20 MB" in response.data


def test_request_documents_on_whatsapp_button(client):
    from translations import TRANSLATIONS
    for lang in ("en", "hi", "kn", "te", "ta"):
        for key in ("request_documents_whatsapp",
                    "request_documents_helper",
                    "request_documents_message"):
            assert TRANSLATIONS[lang][key], (lang, key)
        assert "{pg}" in TRANSLATIONS[lang]["request_documents_message"]
    _room_id(client)
    page = client.get("/tenants")
    # Add tenant form: button + helper, PG name and ready message carried
    # for the JS, disabled until a valid 10-digit number is entered.
    assert b"data-request-documents" in page.data
    assert b"Request documents on WhatsApp" in page.data
    assert b"10-digit WhatsApp number" in page.data
    assert b'data-pg-name="My PG"' in page.data
    assert b"Please send your Aadhaar card copy and passport photo" in page.data
    assert b'aria-disabled="true"' in page.data
    # Compulsory upload rule unchanged.
    assert re.search(rb'name="aadhaar_card" type="file" required', page.data)
    assert re.search(rb'name="passport_photo" type="file" required', page.data)
    # JS validates 10 digits starting 6-9 and builds the wa.me link from
    # the entered phone/WhatsApp number.
    js = client.get("/static/app.js").data
    assert b"data-request-documents" in js
    assert b"/^[6-9][0-9]{9}$/" in js
    assert b"https://wa.me/91" in js
    # Edit tenant form (demo tenant) has the button too.
    client.get("/demo", follow_redirects=True)
    demo_page = client.get("/tenants")
    assert demo_page.data.count(b"data-request-documents") >= 2
    assert b"Request documents on WhatsApp" in demo_page.data

def test_demo_document_labelled_in_edit_tenant(client):
    client.get("/demo", follow_redirects=True)
    page = client.get("/tenants")
    assert b"DEMO-aadhaar-sample-not-real.pdf" in page.data
    assert b"DEMO document" in page.data
    assert b"/tenants/1/documents" not in page.data


# ----- beds / rooms availability -----
def test_availability_counts_update_on_tenant_add_and_remove(client):
    signup(client)
    # Room 101: 4 sharing, 1 tenant -> 3 vacant. Room 102: 1 sharing, full.
    add_room_and_tenant(client, capacity=4)
    tenant_id = latest_id(client, "tenants")
    room_101_id = latest_id(client, "rooms")
    client.post("/rooms", data={"name": "Room 102", "floor": "1st",
                                "capacity": 1, "default_rent": 9000})
    post_new_tenant(client, {
        "name": "Full Room Person", "phone": "9876543214",
        "room_id": latest_id(client, "rooms"), "rent": 9000, "deposit": 0,
        "joining_date": "2026-12-01"}, follow_redirects=True)

    dashboard = client.get("/dashboard")
    assert b"Beds available: 3 vacant" in dashboard.data
    assert b"Room 101" in dashboard.data
    assert b"3 vacant" in dashboard.data            # badge on dashboard card
    # Share availability card was removed completely (Naveen screenshot):
    # no message preview, no share button, no copy availability button.
    assert b"Share availability" not in dashboard.data
    assert b"Copy availability" not in dashboard.data
    assert b"Share on WhatsApp" not in dashboard.data
    assert b"Beds available at" not in dashboard.data

    page = client.get("/availability")               # default: available only
    assert b"Room 101" in page.data
    assert b"4 sharing" in page.data
    assert b"7,000" in page.data                     # rent per bed shown
    assert b"Room 102" not in page.data              # full room filtered
    all_rooms = client.get("/availability?available=0")
    assert b"Room 102" in all_rooms.data
    assert b"FULL" in all_rooms.data                 # full badge

    assert b"Share availability" not in page.data
    rooms_page = client.get("/rooms?available=1")
    assert b"Share availability" not in rooms_page.data
    assert b"Room 101" in rooms_page.data
    assert b"3 vacant" in rooms_page.data            # badge on room card/list

    # Removing the tenant frees the bed: 3 vacant -> 4 vacant automatically.
    client.post(f"/tenants/{tenant_id}/vacate", follow_redirects=True)
    dashboard = client.get("/dashboard")
    assert b"Beds available: 4 vacant" in dashboard.data
    page = client.get("/availability")
    assert b"4 vacant" in page.data

    # Adding a tenant again reduces vacant beds automatically.
    post_new_tenant(client, {
        "name": "New Person", "phone": "9876543215",
        "room_id": room_101_id,
        "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    assert b"Beds available: 3 vacant" in client.get("/dashboard").data


def test_availability_summary_and_no_share_card(client):
    from utils import availability_summary
    rooms = [
        {"name": "Room 101", "floor": "1st floor", "capacity": 4,
         "occupied": 4, "default_rent": 7000},
        {"name": "Room 201", "floor": "2nd floor", "capacity": 3,
         "occupied": 1, "default_rent": 8000},
    ]
    summary = availability_summary(rooms)
    assert (summary["total_beds"], summary["occupied_beds"],
            summary["vacant_beds"], summary["rooms_available"]) == (7, 5, 2, 1)
    assert summary["rooms"][0]["is_available"] is False
    assert summary["rooms"][1]["vacant"] == 2

    # No Share availability card/message/buttons on any page.
    signup(client)
    add_room_and_tenant(client, capacity=2)
    for url in ("/dashboard", "/rooms", "/availability"):
        page = client.get(url)
        assert b"Share availability" not in page.data, url
        assert b"Copy availability" not in page.data, url
        assert b"Share on WhatsApp" not in page.data, url
        assert b"wa.me/?text=" not in page.data, url


def test_availability_labels_translated(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    client.post("/language", data={"language": "kn"}, follow_redirects=True)
    page = client.get("/availability")
    assert "ಲಭ್ಯವಿರುವ ಹಾಸಿಗೆಗಳು".encode() in page.data   # Beds available
    assert "ಖಾಲಿ ಹಾಸಿಗೆಗಳು".encode() in page.data        # Vacant beds
    assert "ಲಭ್ಯತೆ".encode() in page.data                 # Availability nav
    assert b"Share availability" not in page.data


# ----- UPI scanner removed -----
def test_no_upi_scanner_settings_or_qr_page(client):
    signup(client)
    add_room_and_tenant(client)
    tenant_id = latest_id(client, "tenants")
    dashboard = client.get("/dashboard")
    assert b"UPI payment QR" not in dashboard.data
    assert b"upi-pay" not in dashboard.data
    assert client.get(f"/tenants/{tenant_id}/upi-pay").status_code == 404
    settings = client.get("/settings")
    assert b'name="upi_id"' not in settings.data
    assert b'name="upi_payee_name"' not in settings.data
    # Mark paid still records method + reference chosen by the owner.
    month = date.today().strftime("%Y-%m")
    response = client.post("/pay", data={
        "tenant_id": tenant_id, "month": month, "amount": 7000,
        "method": "UPI", "reference": "123456789012"},
        follow_redirects=True)
    assert response.status_code == 200
    assert b"123456789012" in response.data  # receipt page


def test_dashboard_room_wise_still_to_pay_inside_room_cards(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "capacity": 2,
                                "default_rent": 7000})
    room1 = latest_id(client, "rooms")
    client.post("/rooms", data={"name": "Room 102", "capacity": 2,
                                "default_rent": 6000})
    room2 = latest_id(client, "rooms")
    tenant_ids = {}
    for name, room_id, rent in [("Paid Person", room1, 7000),
                                ("Pending Person", room1, 7000),
                                ("Other Room Person", room2, 6000)]:
        post_new_tenant(client, {
            "name": name, "phone": "9876543210",
            "same_whatsapp_as_phone": "1", "room_id": room_id,
            "rent": rent}, follow_redirects=True)
        tenant_ids[name] = latest_id(client, "tenants")
    month = date.today().strftime("%Y-%m")
    # Mark Paid Person fully paid via the pay route.
    client.post("/pay", data={"tenant_id": tenant_ids["Paid Person"],
                              "month": month,
                              "amount": 7000}, follow_redirects=True)
    page = client.get(f"/dashboard?month={month}").data.decode()
    # One card per room; pending tenants inside their room card.
    assert page.count('class="card room-card"') == 2
    cards = page.split('class="card room-card"')
    room1_card = cards[1]
    assert "Room 101" in room1_card
    assert "Paid Person" in room1_card
    assert "Pending Person" in room1_card
    assert "Still to pay" in room1_card
    assert "Other Room Person" not in room1_card
    room2_card = cards[2]
    assert "Room 102" in room2_card
    assert "Other Room Person" in room2_card
    assert "Still to pay" in room2_card
    # Room cards are the only tenant listing (no separate still-pay
    # section): exactly the two room cards asserted above.


def test_same_whatsapp_tick_hides_field_and_uses_phone(client):
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "capacity": 2,
                                "default_rent": 7000})
    page = client.get("/tenants")
    assert b"Same WhatsApp number as phone number" in page.data
    assert b"data-same-whatsapp" in page.data
    assert b"data-whatsapp-field hidden" in page.data
    assert b"This number is on WhatsApp" not in page.data
    js = client.get("/static/app.js")
    assert b"data-same-whatsapp" in js.data
    assert b"field.hidden = checkbox.checked" in js.data
    # Ticked: even if a different WhatsApp number is submitted, the
    # phone number is the WhatsApp number.
    post_new_tenant(client, {
        "name": "Same Number", "phone": "9876543210",
        "same_whatsapp_as_phone": "1", "whatsapp_phone": "9876543299",
        "room_id": latest_id(client, "rooms"), "rent": 7000},
        follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    reminders = client.get(f"/reminders?kind=first&month={month}")
    assert b"wa.me/919876543210" in reminders.data
    assert b"9876543299" not in reminders.data


# ----- clickable room -> room detail (who is in this room) -----
def test_room_click_opens_detail_with_tenants_and_empty_beds(client):
    signup(client)
    client.post("/rooms", data={"name": "101", "floor": "1st",
                                "capacity": 4, "default_rent": 7500})
    room101 = latest_id(client, "rooms")
    client.post("/rooms", data={"name": "502", "floor": "5th",
                                "capacity": 4, "default_rent": 7000})
    room502 = latest_id(client, "rooms")
    # Room 101: one paid (with passport photo), one partial.
    post_new_tenant(client, {
        "name": "Paid Person", "phone": "9876543210",
        "same_whatsapp_as_phone": "1", "room_id": room101, "rent": 7500,
        "deposit": 7500, "joining_date": "2026-12-01",
        "passport_photo": (io.BytesIO(b"\xff\xd8\xff jpegdata"),
                           "passport.jpg")},
        content_type="multipart/form-data", follow_redirects=True)
    paid_id = latest_id(client, "tenants")
    post_new_tenant(client, {
        "name": "Partial Person", "phone": "9876543211",
        "room_id": room101, "rent": 7500, "deposit": 0,
        "joining_date": "2026-12-02"}, follow_redirects=True)
    partial_id = latest_id(client, "tenants")
    post_new_tenant(client, {
        "name": "Other Room Person", "phone": "9876543212",
        "same_whatsapp_as_phone": "1", "room_id": room502, "rent": 7000},
        follow_redirects=True)
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": paid_id, "month": month,
                              "amount": 7500}, follow_redirects=True)
    client.post("/pay", data={"tenant_id": partial_id, "month": month,
                              "amount": 2500}, follow_redirects=True)

    # Room number/name is clickable from dashboard, rooms, availability.
    for url in (f"/dashboard?month={month}", "/rooms", "/availability?available=0"):
        page = client.get(url)
        assert f'href="/rooms/{room101}'.encode() in page.data, url
        assert b'class="room-link"' in page.data, url

    detail = client.get(f"/rooms/{room101}?month={month}")
    assert detail.status_code == 200
    body = detail.data.decode()
    assert "101 - Room details" in body
    assert "Who is in this room" in body
    assert "Paid Person" in body and "Partial Person" in body
    assert "Other Room Person" not in body          # only this room
    assert "9876543210" in body                     # phone
    assert "WhatsApp: 9876543210" in body           # same-number tick
    assert "2026-12-01" in body                     # joining date
    assert "Still to pay" in body and "5,000" in body  # partial balance
    assert "Partial" in body
    # Passport photo thumbnail is shown for Paid Person.
    assert 'class="tenant-photo"' in body
    assert re.search(r'<img class="tenant-photo"[^>]+src="/documents/\d+/view"',
                     body)
    # 4 beds, 2 tenants -> 2 empty-bed slots + add-tenant button.
    assert body.count("Empty bed") == 2
    assert "2 / 4" in body                          # beds filled
    assert f'href="/tenants?room_id={room101}"' in body
    assert "Add tenant to this room" in body
    assert "Back to dashboard" in body and "Back to rooms" in body
    # Actions on the room page.
    assert "Mark paid" in body and "Payment history" in body
    assert "Edit tenant" in body and "Remove tenant" in body

    # Add tenant to this room preselects room 101 and its rent.
    add_page = client.get(f"/tenants?room_id={room101}").data.decode()
    assert f'<option value="{room101}" data-rent-per-person="7500" selected>' in add_page
    assert 'value="7500"' in add_page

    # Another account cannot see this room or its tenants.
    client.get("/logout")
    signup(client, identifier="other2@email.com", pg_name="Other PG")
    other = client.get(f"/rooms/{room101}", follow_redirects=True)
    assert b"Paid Person" not in other.data
    assert b"Room not found" in other.data


def test_room_detail_labels_translated(client):
    signup(client)
    add_room_and_tenant(client, capacity=2)
    room_id = latest_id(client, "rooms")
    client.post("/language", data={"language": "kn"}, follow_redirects=True)
    page = client.get(f"/rooms/{room_id}")
    assert "ಕೊಠಡಿ ವಿವರಗಳು".encode() in page.data        # Room details
    assert "ಈ ಕೊಠಡಿಯಲ್ಲಿ ಯಾರಿದ್ದಾರೆ".encode() in page.data  # Who is in this room
    assert "ಖಾಲಿ ಹಾಸಿಗೆ".encode() in page.data            # Empty bed


# ----- no About part -----
def test_no_about_page_section_or_nav_link(client):
    welcome = client.get("/")
    assert welcome.status_code == 200
    assert b">About<" not in welcome.data
    assert b'href="/about"' not in welcome.data
    assert client.get("/about").status_code == 404

    dashboard = signup(client)
    assert b">About<" not in dashboard.data
    assert b'href="/about"' not in dashboard.data
    assert client.get("/about").status_code == 404


# ----- staff + colourful dashboard -----
def _add_staff(client, name="Ramesh Kumar", role="cook",
               phone="9876543230", salary=18000, **extra):
    data = {"name": name, "role": role, "phone": phone,
            "same_whatsapp_as_phone": "1", "monthly_salary": salary,
            "joining_date": "2026-12-01"}
    data.update(extra)
    return client.post("/staff", data=data, follow_redirects=True)


def test_staff_crud_roles_salary_and_phone_validation(client):
    signup(client)
    # Created account starts with 0 staff.
    page = client.get("/staff")
    assert b"No staff yet" in page.data
    assert b"Total staff" in page.data
    # Role dropdown order: Cook, Helper, Cleaner, then the rest.
    role_options = [page.data.index(f'value="{role}"'.encode())
                    for role in ("cook", "helper", "cleaner", "warden",
                                 "security", "other")]
    assert role_options == sorted(role_options)
    for label in (b">Cook<", b">Helper<", b">Cleaner<", b">Warden<",
                  b">Security<", b">Other<"):
        assert label in page.data
    # Add cook (same WhatsApp tick), helper, cleaner and security.
    response = _add_staff(client)
    assert b"Staff added: Ramesh Kumar" in response.data
    assert b"Ramesh Kumar" in response.data and b"Cook" in response.data
    assert b"18,000" in response.data
    assert b"WhatsApp: 919876543230" in response.data
    response = _add_staff(client, name="Anita Kumari", role="helper",
                          phone="9876543233", salary=10000)
    assert b"Staff added: Anita Kumari" in response.data
    assert b"Anita Kumari" in response.data and b"Helper" in response.data
    _add_staff(client, name="Sunita Devi", role="cleaner",
               phone="9876543231", salary=12000)
    _add_staff(client, name="Prakash Singh", role="security",
               phone="+91 98765 43232", salary=15000)
    page = client.get("/staff")
    assert b"Cleaner" in page.data and b"Security" in page.data
    assert b"55,000" in page.data          # total monthly salary
    # Phone must be exactly 10 digits; bad phone adds nobody.
    response = _add_staff(client, name="Bad Phone", phone="12345")
    assert b"exactly 10 digits" in response.data
    assert b"Bad Phone" not in client.get("/staff").data
    # Edit: change role to warden and salary.
    staff_id = latest_id(client, "staff")
    response = client.post(
        f"/staff/{staff_id}/edit",
        data={"name": "Prakash Singh", "role": "warden",
              "phone": "9876543232", "same_whatsapp_as_phone": "1",
              "monthly_salary": 20000, "joining_date": "2026-12-01"},
        follow_redirects=True)
    assert b"Staff updated: Prakash Singh" in response.data
    assert b"Warden" in response.data and b"20,000" in response.data
    # Remove asks for confirmation naming the staff member, then deletes.
    page = client.get("/staff")
    assert b"Remove staff Prakash Singh (Warden)?" in page.data
    response = client.post(f"/staff/{staff_id}/delete",
                           follow_redirects=True)
    assert b"Staff removed: Prakash Singh" in response.data
    assert b"Prakash Singh" not in client.get("/staff").data


def test_staff_isolated_between_accounts_and_demo_sample(client):
    # Demo has sample staff; a created account has none of them.
    client.get("/demo", follow_redirects=True)
    staff_page = client.get("/staff")
    assert b"Ramesh Kumar" in staff_page.data
    assert b"Anita Kumari" in staff_page.data
    assert b"Helper" in staff_page.data
    assert b"Sunita Devi" in staff_page.data
    assert b"Prakash Singh" in staff_page.data
    demo_staff_id = latest_id(client, "staff")
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    page = client.get("/staff")
    assert b"Ramesh Kumar" not in page.data
    assert b"No staff yet" in page.data
    # Another account cannot edit or delete demo staff.
    client.post(f"/staff/{demo_staff_id}/edit",
                data={"name": "Hacked", "role": "cook",
                      "phone": "9876543299", "monthly_salary": 1},
                follow_redirects=True)
    client.post(f"/staff/{demo_staff_id}/delete", follow_redirects=True)
    client.get("/logout")
    client.get("/demo", follow_redirects=True)
    page = client.get("/staff")
    assert b"Prakash Singh" in page.data and b"Hacked" not in page.data


def test_dashboard_finance_tiles_and_quick_view(client):
    signup(client)
    add_room_and_tenant(client, capacity=4)
    _add_staff(client)
    month = date.today().strftime("%Y-%m")
    dashboard = client.get(f"/dashboard?month={month}")
    # Finance Overview sliding cards; occupancy progress by room.
    assert b'class="finance-cards"' in dashboard.data
    assert b"Occupancy by Room" in dashboard.data
    assert b"occupancy-bar" in dashboard.data
    assert b"25%" in dashboard.data  # 1 of 4 beds filled
    # Saving card uses a rupee symbol in a emerald circle, never a pig.
    assert 'class="finance-icon saving-icon"'.encode() in dashboard.data
    assert "₹".encode() in dashboard.data
    for pig in ("\U0001F437", "\U0001F416", "\U0001F43D"):
        assert pig.encode() not in dashboard.data
    assert b"Finance Overview" in dashboard.data
    assert b"Total Collection" in dashboard.data
    assert b"Amount Due" in dashboard.data
    assert b"Rs 7,000" in dashboard.data
    # Count tiles: Tenants / Beds / Staff / Dues.
    for icon in ("👥", "🛏️", "🧑‍🍳", "🧾"):
        assert icon.encode() in dashboard.data
    assert b"Staff" in dashboard.data and b"Dues" in dashboard.data
    # Quick View: unpaid tenant with Remind To Pay.
    assert b"Quick View" in dashboard.data
    assert b"Unpaid tenants (1)" in dashboard.data
    assert b"Remind To Pay" in dashboard.data
    assert b"Kiran Kumar" in dashboard.data
    # Remind To Pay posts to the reminder sender for that tenant.
    reminded = client.post(
        "/reminders/send",
        data={"tenant_id": latest_id(client, "tenants"),
              "month": month, "kind": "overdue"},
        follow_redirects=True)
    assert b"Kiran Kumar" in reminded.data
    # After paying, Quick View shows paid and everyone-paid message.
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"),
                              "month": month, "amount": ""},
                follow_redirects=True)
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Paid tenants (1)" in dashboard.data
    assert b"Unpaid tenants (0)" in dashboard.data
    assert b"Everyone has paid" in dashboard.data
    assert b"Remind To Pay" not in dashboard.data


def test_staff_and_dashboard_labels_translated(client):
    from translations import TRANSLATIONS
    for lang in ("en", "hi", "kn", "te", "ta"):
        for key in ("finance_overview", "total_collection", "amount_due",
                    "this_month_total_saving", "staff_salary",
                    "staff_salary_paid", "staff_salary_still_to_pay",
                    "saving_staff_salary_note",
                    "quick_view", "remind_to_pay", "staff", "add_staff",
                    "occupancy_by_room", "swipe_hint",
                    "role_cook", "role_helper", "role_cleaner",
                    "role_warden",
                    "role_security", "role_other", "monthly_salary"):
            assert TRANSLATIONS[lang][key], (lang, key)
    signup(client)
    client.post("/language", data={"language": "kn"},
                follow_redirects=True)
    dashboard = client.get("/dashboard")
    assert "ಹಣಕಾಸು ಅವಲೋಕನ".encode() in dashboard.data
    assert "ಸಿಬ್ಬಂದಿ".encode() in dashboard.data
    staff_page = client.get("/staff")
    assert "ಅಡುಗೆಯವರು".encode() in staff_page.data      # Cook
    assert "ಸಹಾಯಕರು".encode() in staff_page.data        # Helper
    assert "ಸ್ವಚ್ಛತೆ ಸಿಬ್ಬಂದಿ".encode() in staff_page.data  # Cleaner
    assert "ಮಾಸಿಕ ಸಂಬಳ".encode() in staff_page.data     # Monthly salary


# ----- staff advance money (took money anytime) -----
def _staff_advance(client, staff_id, amount=1000, taken_on=None,
                   note=""):
    return client.post(
        f"/staff/{staff_id}/advances",
        data={"amount": amount,
              "taken_on": taken_on or date.today().isoformat(),
              "note": note},
        follow_redirects=True)


def test_staff_advance_remaining_salary_example(client):
    signup(client)
    # Naveen's example: salary 15000, took 1000 today, remaining 14000.
    _add_staff(client, name="Prakash Singh", role="security",
               phone="9876543232", salary=15000)
    staff_id = latest_id(client, "staff")
    page = client.get("/staff")
    assert b"Staff took money / Add advance" in page.data
    assert b"Remaining salary to pay" in page.data
    assert b"Rs 15,000" in page.data
    response = _staff_advance(client, staff_id, 1000, note="Home expense")
    assert b"Advance added: Prakash Singh took money" in response.data
    assert b"Total taken this month Rs 1,000" in response.data
    assert b"Remaining salary to pay Rs 14,000" in response.data
    assert b"Home expense" in response.data
    assert b"Advance history" in response.data
    # Multiple advances add up: another 2000 -> taken 3000, left 12000.
    response = _staff_advance(client, staff_id, 2000)
    assert b"Total taken this month Rs 3,000" in response.data
    assert b"Remaining salary to pay Rs 12,000" in response.data
    # Summary: total remaining staff salary to pay.
    assert b"Total remaining staff salary to pay" in response.data
    # Invalid amount adds nothing.
    response = _staff_advance(client, staff_id, 0)
    assert b"more than Rs 0" in response.data
    assert b"Total taken this month" in client.get("/staff").data
    # Edit the second advance 2000 -> 500: taken 1500, remaining 13500.
    advance_id = latest_id(client, "staff_advances")
    response = client.post(
        f"/staff/{staff_id}/advances/{advance_id}/edit",
        data={"amount": 500, "taken_on": date.today().isoformat(),
              "note": "Corrected"},
        follow_redirects=True)
    assert b"Advance updated" in response.data
    assert b"Remaining salary to pay Rs 13,500" in response.data
    assert b"Corrected" in response.data
    # Remove asks confirmation naming staff/amount/date, then deletes:
    # back to taken 1000, remaining 14000.
    page = client.get("/staff")
    assert b"Remove advance: Prakash Singh Rs 500" in page.data
    response = client.post(
        f"/staff/{staff_id}/advances/{advance_id}/delete",
        follow_redirects=True)
    assert b"Advance removed for Prakash Singh" in response.data
    assert b"Remaining salary to pay Rs 14,000" in response.data


def test_staff_advance_month_reset_and_salary_settlement(client):
    signup(client)
    _add_staff(client, name="Prakash Singh", role="security",
               phone="9876543232", salary=15000)
    staff_id = latest_id(client, "staff")
    today = date.today()
    month = today.strftime("%Y-%m")
    _staff_advance(client, staff_id, 1000)
    # Next month resets: no advances, full salary remaining again.
    next_year = today.year + (today.month == 12)
    next_month = f"{next_year}-{(today.month % 12) + 1:02d}"
    page = client.get(f"/staff?month={next_month}")
    assert b"No advance taken this month" in page.data
    assert b"Rs 15,000" in page.data
    # Mark remaining salary paid for this month: settled, remaining 0.
    response = client.post(
        f"/staff/{staff_id}/salary/settle", data={"month": month},
        follow_redirects=True)
    assert b"Salary settled for Prakash Singh" in response.data
    assert b"advance taken Rs 1,000" in response.data
    assert b"remaining salary paid Rs 14,000" in response.data
    assert b"Salary settled for this month" in response.data
    # Settled month is locked: adding an advance is refused.
    response = _staff_advance(client, staff_id, 500)
    assert b"already settled" in response.data
    assert b"Undo the salary settlement first" in response.data
    # Undo settlement, then advances work again.
    response = client.post(
        f"/staff/{staff_id}/salary/undo-settlement",
        data={"month": month}, follow_redirects=True)
    assert b"Salary settlement undone" in response.data
    response = _staff_advance(client, staff_id, 500)
    assert b"Remaining salary to pay Rs 13,500" in response.data


def test_staff_advance_exceeding_salary_warns(client):
    signup(client)
    _add_staff(client, name="Sunita Devi", role="cleaner",
               phone="9876543231", salary=12000)
    staff_id = latest_id(client, "staff")
    response = _staff_advance(client, staff_id, 13000)
    assert b"Warning: Sunita Devi has taken Rs 13,000" in response.data
    assert b"more than the monthly salary Rs 12,000" in response.data
    assert b"Extra taken beyond salary: Rs 1,000" in response.data
    assert b"Remaining salary to pay is Rs 0" in response.data
    page = client.get("/staff")
    assert "advance taken is more than the salary".encode() in page.data


def test_staff_advances_isolated_and_demo_sample(client):
    # Demo: Prakash salary 15000, sample advance 1000, remaining 14000.
    client.get("/demo", follow_redirects=True)
    page = client.get("/staff")
    assert b"Prakash Singh" in page.data
    assert b"Demo advance" in page.data
    assert b"Rs 14,000" in page.data
    demo_staff_id = latest_id(client, "staff")
    demo_advance_id = latest_id(client, "staff_advances")
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    page = client.get("/staff")
    assert b"Demo advance" not in page.data
    # Another account cannot add/edit/remove/settle demo staff money.
    for url, data in (
            (f"/staff/{demo_staff_id}/advances",
             {"amount": 999, "taken_on": date.today().isoformat()}),
            (f"/staff/{demo_staff_id}/advances/{demo_advance_id}/edit",
             {"amount": 999, "taken_on": date.today().isoformat()}),
            (f"/staff/{demo_staff_id}/advances/{demo_advance_id}/delete",
             {}),
            (f"/staff/{demo_staff_id}/salary/settle",
             {"month": date.today().strftime("%Y-%m")})):
        client.post(url, data=data, follow_redirects=True)
    client.get("/logout")
    client.get("/demo", follow_redirects=True)
    page = client.get("/staff")
    assert b"Demo advance" in page.data
    assert b"Rs 999" not in page.data
    assert b"Salary settled for this month" not in page.data


def test_staff_advance_labels_translated(client):
    from translations import TRANSLATIONS
    keys = ("staff_took_money", "advance_amount", "advance_date",
            "add_advance", "advance_history", "total_taken_this_month",
            "remaining_salary_to_pay", "total_remaining_staff_salary",
            "mark_remaining_salary_paid", "salary_settled",
            "undo_salary_settlement", "advance_exceeds_salary")
    for lang in ("en", "hi", "kn", "te", "ta"):
        for key in keys:
            assert TRANSLATIONS[lang][key], (lang, key)
    # Same key set in every language.
    key_sets = {lang: set(TRANSLATIONS[lang])
                for lang in ("en", "hi", "kn", "te", "ta")}
    assert len({frozenset(s) for s in key_sets.values()}) == 1
    signup(client)
    _add_staff(client)
    client.post("/language", data={"language": "kn"},
                follow_redirects=True)
    page = client.get("/staff")
    assert "ಸಿಬ್ಬಂದಿ ಹಣ ತೆಗೆದುಕೊಂಡರು".encode() in page.data
    assert "ಕೊಡಬೇಕಾದ ಉಳಿದ ಸಂಬಳ".encode() in page.data


def test_dashboard_total_saving_counts_staff_salary_only_after_giving(client):
    signup(client)
    # Rent collection Rs 14,500 for December 2026.
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 4, "default_rent": 14500})
    post_new_tenant(client, {
        "name": "Kiran Kumar", "phone": "9876543213",
        "room_id": latest_id(client, "rooms"), "rent": 14500,
        "deposit": 14500, "joining_date": "2026-12-01"},
        follow_redirects=True)
    _add_staff(client, name="Prakash Singh", role="security",
               phone="9876543232", salary=15000)
    staff_id = latest_id(client, "staff")
    month = "2026-12"
    client.post("/pay", data={"tenant_id": latest_id(client, "tenants"),
                              "month": month, "amount": ""},
                follow_redirects=True)

    # Nothing given to staff yet: unpaid salary is NOT deducted.
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"This Month Total Saving" in dashboard.data
    assert b"Total Collection Rs 14,500" in dashboard.data
    assert b"Staff salary paid Rs 0" in dashboard.data
    assert b"This Month Total Saving Rs 14,500" in dashboard.data
    assert b"Staff salary still to pay: Rs 15,000" in dashboard.data
    assert (b"Staff salary is deducted only after giving. "
            b"Unpaid salary is not deducted yet.") in dashboard.data
    assert b"finance-card saving negative" not in dashboard.data
    # Staff tile shows count only: no salary / salary-to-pay text in it.
    tile_start = dashboard.data.index(b"tile-staff")
    tile = dashboard.data[tile_start:dashboard.data.index(b"</a>", tile_start)]
    assert b"<strong>1</strong>" in tile
    assert b"salary" not in tile.lower()
    assert b"Rs" not in tile

    # Advance Rs 1,000 given: only that paid amount is deducted.
    _staff_advance(client, staff_id, 1000, taken_on="2026-12-18")
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Staff salary paid Rs 1,000" in dashboard.data
    assert b"This Month Total Saving Rs 13,500" in dashboard.data
    assert b"Staff salary still to pay: Rs 14,000" in dashboard.data

    # Remaining Rs 14,000 paid/settled: full salary now deducted.
    client.post(f"/staff/{staff_id}/salary/settle",
                data={"month": month}, follow_redirects=True)
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Staff salary paid Rs 15,000" in dashboard.data
    assert b"This Month Total Saving Rs -500" in dashboard.data
    assert b"Staff salary still to pay: Rs 0" in dashboard.data
    assert b"finance-card saving negative" in dashboard.data

    # Undoing settlement makes the remaining salary unpaid again, so
    # it comes back out of the saving calculation.
    client.post(f"/staff/{staff_id}/salary/undo-settlement",
                data={"month": month}, follow_redirects=True)
    dashboard = client.get(f"/dashboard?month={month}")
    assert b"Staff salary paid Rs 1,000" in dashboard.data
    assert b"This Month Total Saving Rs 13,500" in dashboard.data
    assert b"Staff salary still to pay: Rs 14,000" in dashboard.data

    # Month-wise: next month has no collection and nothing given to
    # staff yet, so saving is Rs 0 (not negative) and the full salary
    # is shown separately as still to pay.
    dashboard = client.get("/dashboard?month=2027-01")
    assert b"Staff salary paid Rs 0" in dashboard.data
    assert b"This Month Total Saving Rs 0" in dashboard.data
    assert b"Staff salary still to pay: Rs 15,000" in dashboard.data
    assert b"finance-card saving negative" not in dashboard.data
    # Month before the staff member joined: nothing paid or still due.
    dashboard = client.get("/dashboard?month=2026-11")
    assert b"Staff salary paid Rs 0" in dashboard.data
    assert b"This Month Total Saving Rs 0" in dashboard.data
    assert b"Staff salary still to pay: Rs 0" in dashboard.data


# ----- vacate notice / deposit refund -----
def add_vacate_notice(client, tenant_id, given, vacating, **extra):
    return client.post(f"/tenants/{tenant_id}/vacate-notice", data={
        "notice_given_date": given, "vacating_date": vacating, **extra},
        follow_redirects=True)


def test_vacate_notice_badge_upcoming_and_short_notice_warning(client):
    from datetime import timedelta
    signup(client)
    add_room_and_tenant(client, capacity=2)  # rent 7000, deposit 7000
    tenant_id = latest_id(client, "tenants")
    today = date.today()
    vacating = today + timedelta(days=10)
    response = add_vacate_notice(
        client, tenant_id, today.isoformat(), vacating.isoformat(),
        reason="Job change")
    # Notice period calculated; 10 days < default 30-day setting warns.
    assert b"notice period 10 days" in response.data
    assert b"less than your PG notice period setting of 30 days" \
        in response.data
    assert f"Vacating on {vacating.isoformat()}".encode() in response.data
    dashboard = client.get("/dashboard")
    assert b"Upcoming vacates (1)" in dashboard.data
    assert b"Kiran Kumar" in dashboard.data
    vacates = client.get("/vacates")
    assert b"Job change" in vacates.data
    # Refund preview: deposit 7000 - pending rent 7000 - 0 = Rs 0.
    assert b"Refund to tenant Rs 0" in vacates.data
    # Second active notice for same tenant is refused.
    response = add_vacate_notice(
        client, tenant_id, today.isoformat(),
        (today + timedelta(days=40)).isoformat())
    assert b"already has an active vacate notice" in response.data
    # Vacating before notice given date is rejected.
    notice_id = latest_id(client, "vacate_notices")
    response = client.post(f"/vacate-notices/{notice_id}/edit", data={
        "notice_given_date": today.isoformat(),
        "vacating_date": (today - timedelta(days=1)).isoformat()},
        follow_redirects=True)
    assert b"cannot be before the notice given date" in response.data
    # Cancel removes badge + upcoming entry; tenant stays.
    response = client.post(f"/vacate-notices/{notice_id}/cancel",
                           follow_redirects=True)
    assert b"Vacate notice cancelled for Kiran Kumar" in response.data
    assert b"Upcoming vacates (0)" in client.get("/dashboard").data
    assert b"No upcoming vacates." in client.get("/vacates").data


def test_complete_vacate_refund_calculation_and_refund_paid(client):
    from datetime import timedelta
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 1, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Kiran Kumar", "phone": "9876543213",
        "same_whatsapp_as_phone": "1",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 10000,
        "joining_date": date.today().replace(day=1).isoformat()},
        follow_redirects=True)
    tenant_id = latest_id(client, "tenants")
    today = date.today()
    # No rent paid: pending 7000. Notice 30 days, vacating today.
    add_vacate_notice(
        client, tenant_id,
        (today - timedelta(days=30)).isoformat(), today.isoformat(),
        deductions=500, deduction_note="Wall damage")
    notice_id = latest_id(client, "vacate_notices")
    # Refund = 10000 - 7000 - 500 maintenance charge = 2500.
    vacates = client.get("/vacates")
    assert b"Refund to tenant Rs 2,500" in vacates.data
    assert b"Maintenance charge (Rs)" in vacates.data
    assert b"Deductions" not in vacates.data
    # WhatsApp confirmation carries vacate date + refund amount.
    response = client.post(f"/vacate-notices/{notice_id}/whatsapp")
    assert b"wa.me/919876543213" in response.data
    assert b"Deposit refund amount: Rs 2,500" in response.data
    assert b"maintenance charge Rs 500" in response.data
    assert b"deductions" not in response.data
    assert today.isoformat().encode() in response.data
    # On the vacating date itself the bed is still occupied: manual
    # complete is blocked and the tenant is still upcoming.
    response = client.post(f"/vacate-notices/{notice_id}/complete",
                           data={"deductions": 500,
                                 "deduction_note": "Wall damage"},
                           follow_redirects=True)
    assert b"Cannot complete vacate on or before the vacating date" \
        in response.data
    assert b"bed available from" in response.data
    assert b"Upcoming vacates (1)" in client.get("/dashboard").data
    # From the next day the bed is empty automatically, history is
    # kept and the refund remains pending until marked paid.
    client.application.config["TODAY_OVERRIDE"] = (
        today + timedelta(days=1)).isoformat()
    dashboard = client.get("/dashboard")
    assert b"Upcoming vacates (0)" in dashboard.data
    tenants_page = client.get("/tenants")
    assert b"Removed / vacated tenants" in tenants_page.data
    # Refund paid marking with date + method.
    response = client.post(f"/vacate-notices/{notice_id}/refund-paid",
                           data={"refund_paid_on": today.isoformat(),
                                 "refund_method": "UPI"},
                           follow_redirects=True)
    assert b"Deposit refund Rs 2,500 paid to Kiran Kumar" in response.data
    vacates = client.get("/vacates")
    assert b"Refund paid" in vacates.data and b"UPI" in vacates.data
    # Marking again is refused.
    response = client.post(f"/vacate-notices/{notice_id}/refund-paid",
                           data={}, follow_redirects=True)
    assert b"already marked paid" in response.data


def test_complete_vacate_blocked_before_date_and_negative_refund(client):
    from datetime import timedelta
    signup(client)
    add_room_and_tenant(client)  # rent 7000, deposit 7000, unpaid
    tenant_id = latest_id(client, "tenants")
    today = date.today()
    vacating = today + timedelta(days=30)
    add_vacate_notice(client, tenant_id, today.isoformat(),
                      vacating.isoformat(), deductions=1000)
    notice_id = latest_id(client, "vacate_notices")
    # Pending rent covers joining month to vacating month (Dec + Jan
    # = 14000), so refund = 7000 - 14000 - 1000 = -8000: tenant owes.
    assert b"Tenant still owes owner Rs 8,000" in \
        client.get("/vacates").data
    # Cannot complete before the vacating date.
    response = client.post(f"/vacate-notices/{notice_id}/complete",
                           data={"deductions": 1000},
                           follow_redirects=True)
    assert b"Cannot complete vacate on or before the vacating date" \
        in response.data
    assert b"Upcoming vacates (1)" in client.get("/dashboard").data
    # Move vacating date to today: still occupied today, then
    # auto-vacated from tomorrow with no refund to pay.
    client.post(f"/vacate-notices/{notice_id}/edit", data={
        "notice_given_date": (today - timedelta(days=30)).isoformat(),
        "vacating_date": today.isoformat(), "deductions": 1000},
        follow_redirects=True)
    response = client.post(f"/vacate-notices/{notice_id}/complete",
                           data={"deductions": 1000},
                           follow_redirects=True)
    assert b"Cannot complete vacate on or before" in response.data
    client.application.config["TODAY_OVERRIDE"] = (
        today + timedelta(days=1)).isoformat()
    assert b"Tenant still owes owner Rs 1,000" in \
        client.get("/vacates").data
    response = client.post(f"/vacate-notices/{notice_id}/refund-paid",
                           data={}, follow_redirects=True)
    assert b"No deposit refund to pay" in response.data


def test_vacate_notice_setting_isolation_and_demo_sample(client):
    from datetime import timedelta
    # Demo has a sample upcoming vacate; created account starts with none.
    demo = client.get("/demo", follow_redirects=True)
    assert b"Upcoming vacates (1)" in demo.data
    assert b"Priya Nair" in demo.data
    client.get("/logout")
    signup(client)
    assert b"Upcoming vacates (0)" in client.get("/dashboard").data
    assert b"Priya Nair" not in client.get("/vacates").data
    # Notice period setting editable in Settings (default 30).
    settings = client.get("/settings")
    assert b"Vacate notice period (days)" in settings.data
    assert b'value="30"' in settings.data
    client.post("/settings", data={
        "owner_name": "Naveen Kumar", "pg_name": "My PG", "due_day": 6,
        "notice_period_days": 15}, follow_redirects=True)
    assert b'value="15"' in client.get("/settings").data
    # 20-day notice no longer warns against the 15-day setting.
    add_room_and_tenant(client)
    tenant_id = latest_id(client, "tenants")
    today = date.today()
    response = add_vacate_notice(
        client, tenant_id, today.isoformat(),
        (today + timedelta(days=20)).isoformat())
    assert b"notice period 20 days" in response.data
    assert b"less than your PG notice period" not in response.data
    notice_id = latest_id(client, "vacate_notices")
    # Another account cannot see or act on this notice.
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    assert b"Kiran Kumar" not in client.get("/vacates").data
    for action in ("cancel", "complete", "whatsapp", "refund-paid"):
        response = client.post(f"/vacate-notices/{notice_id}/{action}",
                               data={}, follow_redirects=True)
        assert b"Vacate notice not found" in response.data
    response = client.post(f"/tenants/{tenant_id}/vacate-notice", data={
        "notice_given_date": today.isoformat(),
        "vacating_date": (today + timedelta(days=30)).isoformat()},
        follow_redirects=True)
    assert b"Tenant not found" in response.data


def test_vacate_labels_in_all_languages(client):
    from translations import TRANSLATIONS
    keys = ("vacate_notice", "add_vacate_notice", "notice_given_date",
            "vacating_date", "upcoming_vacates", "vacating_on",
            "complete_vacate", "deposit_refund", "refund_to_tenant",
            "mark_refund_paid", "notice_period_days_setting",
            "maintenance_charge", "maintenance_note",
            "bed_available_from", "bed_occupied_until")
    for lang in ("en", "hi", "kn", "te", "ta"):
        for key in keys:
            assert TRANSLATIONS[lang][key], (lang, key)
    signup(client)
    client.post("/language", data={"language": "kn"})
    vacates = client.get("/vacates")
    assert "ಮುಂಬರುವ ಖಾಲಿಗಳು".encode() in vacates.data
    client.post("/language", data={"language": "ta"})
    assert "வரவிருக்கும் காலிகள்".encode() in client.get("/vacates").data


def test_bed_empty_only_after_vacating_date_fixed_dates(client):
    """Vacating 20 Dec: occupied through 20 Dec, empty from 21 Dec."""
    from utils import bed_available_from
    assert bed_available_from("2026-12-20").isoformat() == "2026-12-21"
    assert bed_available_from(date(2026, 12, 31)).isoformat() == "2027-01-01"

    client.application.config["TODAY_OVERRIDE"] = "2026-12-18"
    signup(client)
    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 1, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    post_new_tenant(client, {
        "name": "Kiran Kumar", "phone": "9876543213",
        "same_whatsapp_as_phone": "1", "room_id": room_id,
        "rent": 7000, "deposit": 10000, "joining_date": "2026-12-01"},
        follow_redirects=True)
    tenant_id = latest_id(client, "tenants")
    response = add_vacate_notice(
        client, tenant_id, "2026-11-20", "2026-12-20",
        deductions=500, deduction_note="Wall damage")
    assert b"vacating on 2026-12-20" in response.data
    assert b"bed available from 2026-12-21" in response.data
    notice_id = latest_id(client, "vacate_notices")

    def try_add_replacement(joining="2026-12-21"):
        return post_new_tenant(client, {
            "name": "New Person", "phone": "9876543214",
            "room_id": room_id, "rent": 7000, "deposit": 7000,
            "joining_date": joining}, follow_redirects=True)

    # 18 Dec and 20 Dec: bed still occupied, not counted vacant,
    # shown as available from 21 Dec, replacement blocked.
    for fixed_day in ("2026-12-18", "2026-12-20"):
        client.application.config["TODAY_OVERRIDE"] = fixed_day
        dashboard = client.get("/dashboard?month=2026-12")
        assert b"Upcoming vacates (1)" in dashboard.data
        assert b"Bed available from 2026-12-21" in dashboard.data
        assert b"1 / 1" in dashboard.data
        assert b"0 vacant" in dashboard.data
        availability = client.get("/availability")
        assert b"Room 101" in availability.data
        assert b"Bed occupied until 2026-12-20" in availability.data
        assert b"Bed available from 2026-12-21" in availability.data
        room_page = client.get(f"/rooms/{room_id}?month=2026-12")
        assert b"Kiran Kumar" in room_page.data
        assert b"Bed available from 2026-12-21" in room_page.data
        assert b"Empty bed" not in room_page.data
        response = try_add_replacement()
        assert b"That room is full" in response.data
        assert b"bed is available from 2026-12-21" in response.data
        assert b"New Person added" not in response.data

    # Completing on 20 Dec itself is blocked too.
    response = client.post(f"/vacate-notices/{notice_id}/complete",
                           data={"deductions": 500},
                           follow_redirects=True)
    assert b"Cannot complete vacate on or before" in response.data
    assert b"Upcoming vacates (1)" in client.get("/dashboard").data

    # 21 Dec: bed empty automatically, tenant in vacated history,
    # refund (10000 - 7000 pending - 500 maintenance) still pending.
    client.application.config["TODAY_OVERRIDE"] = "2026-12-21"
    availability = client.get("/availability")
    assert b"0 / 1" in availability.data
    assert b"1 vacant" in availability.data
    dashboard = client.get("/dashboard?month=2026-12")
    assert b"Upcoming vacates (0)" in dashboard.data
    assert b"1 vacant" in dashboard.data
    tenants_page = client.get("/tenants")
    assert b"Removed / vacated tenants" in tenants_page.data
    assert b"Kiran Kumar" in tenants_page.data
    vacates = client.get("/vacates")
    assert b"Bed available from: 2026-12-21" in vacates.data
    assert b"Refund to tenant Rs 2,500" in vacates.data
    response = client.post(f"/vacate-notices/{notice_id}/refund-paid",
                           data={"refund_paid_on": "2026-12-21",
                                 "refund_method": "UPI"},
                           follow_redirects=True)
    assert b"Deposit refund Rs 2,500 paid to Kiran Kumar" in response.data

    # Replacement tenant can now be added to the freed bed.
    response = try_add_replacement()
    assert b"New Person added" in response.data
    room_page = client.get(f"/rooms/{room_id}?month=2026-12")
    assert b"New Person" in room_page.data
    assert b"Empty bed" not in room_page.data


def test_emerald_mint_theme_design_and_active_nav(client):
    # Welcome screen has the emoji hero row and themed stylesheet.
    welcome = client.get("/")
    assert b"welcome-emoji" in welcome.data
    css = client.get("/static/style.css")
    assert css.status_code == 200
    for marker in (b"linear-gradient", b".nav-active", b".finance-card",
                   b".tile-icon", b"prefers-reduced-motion",
                   b"@media (max-width: 760px)",
                   # Emerald Mint: deep emerald primary, mint soft
                   # backgrounds and white cards everywhere.
                   b"--brand-950: #022c22", b"--brand-700: #047857",
                   b"--brand-600: #059669", b"--brand-500: #10b981",
                   b"--brand-100: #d1fae5", b"--brand-50: #ecfdf5",
                   b"background: rgba(255, 255, 255, .97)",
                   # Paid green and overdue/due red stay clear.
                   b"--paid: #16a34a", b"--paid-bg: #dcfce7",
                   b"--due: #b91c1c", b"--due-bg: #fee2e2"):
        assert marker in css.data, marker
    # Rejected rainbow/indigo and replaced royal-blue palettes must
    # not come back anywhere (login/header/nav/buttons/cards).
    lowered = css.data.lower()
    for rejected in (b"rainbow", b"royal", b"blue", b"indigo", b"violet",
                     b"#ec4899", b"#db2777", b"#be185d",
                     b"#f97316", b"#ea580c", b"#c2410c", b"#f59e0b",
                     b"#fbbf24", b"#38bdf8", b"#0ea5e9",
                     b"#1e1b4b", b"#6d28d9", b"#7c3aed", b"#ede9fe",
                     b"#0a1f5c", b"#0f2a6b", b"#1e40af", b"#1d4ed8",
                     b"#2563eb", b"#2f6bff", b"#7aa7ff", b"#a9c4ff",
                     b"#c9dcff", b"#dbeafe", b"#eff6ff",
                     b"rgba(18, 48, 122", b"rgba(18,48,122",
                     b"rgba(10, 31, 92", b"rgba(29, 78, 216",
                     b"rgba(29,78,216", b"rgba(237,233,254"):
        assert rejected not in lowered, rejected
    # Dashboard nav highlights Dashboard; Rooms page highlights Rooms.
    signup(client)
    dashboard = client.get("/dashboard").data.decode()
    assert 'class="nav-active" aria-current="page">📊' in dashboard
    rooms = client.get("/rooms").data.decode()
    assert 'class="nav-active" aria-current="page">🚪' in rooms


def test_welcome_page_animation_and_reduced_motion(client):
    welcome = client.get("/").data.decode()
    # Tab hooks for the animated Create account / Login switch.
    assert 'id="tab-signup" class="tab-active" aria-pressed="true"' in welcome
    assert 'id="tab-login" aria-pressed="false"' in welcome
    assert 'id="signup-form" class="auth-form"' in welcome
    assert 'id="login-form" class="auth-form"' in welcome
    assert 'welcome-tagline' not in welcome
    # Simple clean login: no info boxes/divider text, Explore demo kept.
    assert "Just want to see how it works" not in welcome
    assert "account starts empty" not in welcome
    assert "or just look around" not in welcome
    assert 'href="/demo"' in welcome
    css = client.get("/static/style.css").data
    for marker in (b"@keyframes welcome-bg-drift",      # background zoom/pan
                                      b"@keyframes welcome-card-in",       # card fade + slide up
                   b"@keyframes welcome-icon-pop",      # staggered icon entrance
                   b"@keyframes welcome-rise-in",       # title/tagline/tabs/form
                   b"@keyframes welcome-form-in",       # tab switch transition
                   b".welcome-emoji span:nth-child(4)",  # stagger delays
                   b".tabs button.tab-active",
                   b".welcome-card button:hover",
                   b".welcome-card button:active",      # tap press
                   b"max-width: 340px",                 # compact login card
                   b"animation: none !important"):      # reduced motion stops all
        assert marker in css, marker
    js = client.get("/static/app.js").data
    assert b"auth-form-enter" in js
    assert b"tab-active" in js
    assert b"aria-pressed" in js


def test_even_alignment_layout_system(client):
    css = client.get("/static/style.css").data
    for marker in (b"--space-4: 16px", b"--radius: 16px",
                   b"--control-height: 44px",
                   b"scroll-snap-type: x mandatory",           # sliding cards
                   b"flex-basis: min(68%, 260px)",             # compact, next peeks in
                   b".occupancy-bar",                          # occupancy progress
                   b".logout-pill", b"Compact aligned dashboard",
                   b"align-items: stretch",
                   b"@media (max-width: 860px)"):
        assert marker in css, marker
    # Oversized amounts/headings from the uncomfortable look are gone.
    assert b"clamp(26px, 5vw, 38px)" not in css
    assert b"font-size: clamp(26px, 4vw, 34px)" not in css
    signup(client)
    dashboard = client.get("/dashboard").data.decode()
    # Month switcher is an aligned row with the month centred.
    assert 'class="month-nav"' in dashboard
    assert 'class="month-label"' in dashboard
    # Language selector sits on the brand row, before the nav row.
    assert dashboard.index('class="lang-switch"') < dashboard.index("<nav>")


# ----- receipt downloads: ZIP folder, single PDF, CSV headers -----
def test_download_all_receipts_zip_month_folder_pdfs_and_csv(client):
    import zipfile
    signup(client, pg_name="Naksahthra")
    client.post("/rooms", data={"name": "101", "floor": "1st",
                                "capacity": 3, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    for index, (name, rent) in enumerate(
            (("Aaaa", 7500), ("Bbbb", 7000), ("Nnnnn", 7000))):
        post_new_tenant(client, {
            "name": name, "phone": f"987654321{index}", "room_id": room_id,
            "rent": rent, "deposit": 0, "joining_date": "2026-12-01"},
            follow_redirects=True)
        client.post("/pay", data={
            "tenant_id": latest_id(client, "tenants"), "month": "2026-12",
            "amount": "", "method": "UPI" if name == "Nnnnn" else "Cash"},
            follow_redirects=True)

    page = client.get("/payments?month=2026-12")
    assert b"Payments &amp; receipts (3)" in page.data
    assert b"Download all receipts" in page.data
    assert b"Export payments CSV" in page.data
    assert b"Download receipt PDF" in page.data
    assert b"Amount paid: Rs 7,500" in page.data
    assert b"Balance pending: Rs 0" in page.data
    assert b"/reports/receipts.zip?month=2026-12" in page.data

    response = client.get("/reports/receipts.zip?month=2026-12")
    assert response.status_code == 200
    assert response.mimetype == "application/zip"
    disposition = response.headers["Content-Disposition"]
    assert disposition.startswith("attachment;")
    assert "December 2026 Receipts.zip" in disposition
    assert int(response.headers["Content-Length"]) == len(response.data)
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        names = archive.namelist()
        assert names == [
            "December 2026 Receipts/",
            "December 2026 Receipts/Receipt_001_-_Aaaa_-_101.pdf",
            "December 2026 Receipts/Receipt_002_-_Bbbb_-_101.pdf",
            "December 2026 Receipts/Receipt_003_-_Nnnnn_-_101.pdf",
            "December 2026 Receipts/Payments summary.csv",
        ]
        pdf = archive.read(names[1])
        assert pdf.startswith(b"%PDF-1.4")
        assert b"Receipt 001 - Aaaa" in pdf
        assert b"Amount paid: Rs 7,500" in pdf
        assert b"Balance pending: Rs 0" in pdf
        assert archive.testzip() is None
        summary = archive.read(names[-1]).decode("utf-8-sig")
    assert "Amount paid,Balance pending" in summary
    assert '001,Aaaa,101,December 2026,"Rs 7,500",Rs 0' in summary
    assert '003,Nnnnn,101,December 2026,"Rs 7,000",Rs 0' in summary
    assert 'Total amount paid,"Rs 21,500"' in summary

    # Single receipt PDF downloads directly with a clear file name.
    payment_id = latest_id(client, "payments")
    single = client.get(f"/payments/{payment_id}/receipt.pdf")
    assert single.status_code == 200
    assert single.mimetype == "application/pdf"
    assert "Receipt_003_-_Nnnnn_-_101.pdf" in single.headers["Content-Disposition"]
    assert single.data.startswith(b"%PDF-1.4")
    assert b"Receipt No: 003" in single.data
    assert b"Amount paid: Rs 7,000" in single.data
    assert b"Balance pending: Rs 0" in single.data

    # Export payments CSV + pending CSV have real download headers.
    exported = client.get("/reports/payments.csv?month=2026-12")
    assert exported.mimetype == "text/csv"
    assert "December 2026 Payments.csv" in exported.headers["Content-Disposition"]
    assert b"Receipt number,Tenant,Room" in exported.data
    assert b"Amount paid,Balance pending" in exported.data
    assert b'"Rs 7,500"' in exported.data
    pending = client.get("/reports/pending.csv?month=2026-12")
    assert pending.headers["Content-Disposition"].startswith("attachment;")
    assert "pending-2026-12.csv" in pending.headers["Content-Disposition"]
    assert int(pending.headers["Content-Length"]) == len(pending.data)

    # Another month has no December receipts; labels follow language,
    # but the ZIP/folder name stays the clear English month name.
    client.post("/language", data={"language": "kn"})
    kannada_page = client.get("/payments?month=2026-12")
    assert "ಎಲ್ಲಾ ರಶೀದಿಗಳನ್ನು ಡೌನ್‌ಲೋಡ್ ಮಾಡಿ".encode() in kannada_page.data
    january = client.get("/reports/receipts.zip?month=2027-01")
    assert "January 2027 Receipts.zip" in january.headers["Content-Disposition"]
    with zipfile.ZipFile(io.BytesIO(january.data)) as archive:
        assert not any(name.endswith(".pdf") for name in archive.namelist())
        assert "January 2027 Receipts/Payments summary.csv" in archive.namelist()

    # Account isolation: another PG cannot download this receipt/ZIP data.
    client.get("/logout")
    signup(client, identifier="other@email.com", pg_name="Other PG")
    assert client.get(f"/payments/{payment_id}/receipt.pdf").status_code == 404
    other_zip = client.get("/reports/receipts.zip?month=2026-12")
    with zipfile.ZipFile(io.BytesIO(other_zip.data)) as archive:
        assert not any(name.endswith(".pdf") for name in archive.namelist())
        assert b"Aaaa" not in archive.read(
            "December 2026 Receipts/Payments summary.csv")


# ----- Search Everything: grouped, live, recent, isolated -----
def test_search_everything_grouped_live_recent_and_isolated(client):
    signup(client, pg_name="Search PG")
    dashboard = client.get("/dashboard").data.decode()
    assert 'class="global-search"' in dashboard
    assert 'action="/search"' in dashboard
    assert "Search Everything" in dashboard

    client.post("/rooms", data={"name": "Room 101", "floor": "1st",
                                "capacity": 4, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    post_new_tenant(client, {
        "name": "Search Tenant", "phone": "9876543210",
        "whatsapp_phone": "8765432109",
        "email": "search.tenant@example.com", "room_id": room_id,
        "rent": 7000, "deposit": 7000, "joining_date": "2026-12-01"},
        follow_redirects=True)
    tenant_id = latest_id(client, "tenants")
    client.post("/staff", data={
        "name": "Ravi Cook", "role": "cook", "phone": "7654321098",
        "same_whatsapp_as_phone": "1", "monthly_salary": 15000,
        "joining_date": "2026-12-01"}, follow_redirects=True)
    staff_id = latest_id(client, "staff")
    client.post("/pay", data={
        "tenant_id": tenant_id, "month": "2026-12", "amount": "7000",
        "method": "UPI", "reference": "TXNSEARCH123"},
        follow_redirects=True)
    payment_id = latest_id(client, "payments")
    client.post(f"/tenants/{tenant_id}/vacate-notice", data={
        "notice_given_date": "2026-12-18", "vacating_date": "2027-01-20",
        "reason": "Job transfer", "deductions": "500",
        "deduction_note": "Painting"}, follow_redirects=True)
    notice_id = latest_id(client, "vacate_notices")

    def groups(query):
        response = client.get("/search.json", query_string={"q": query})
        assert response.status_code == 200
        data = response.get_json()
        return data, {group["key"]: group for group in data["groups"]}

    # Tenant by name, partial phone, separate WhatsApp and email.
    for query in ("Search Tenant", "98765", "+91 87654",
                  "search.tenant@example.com", "Room 101 Search"):
        data, grouped = groups(query)
        assert grouped["tenants"]["count"] == 1, query
        result = grouped["tenants"]["results"][0]
        assert result["title"] == "Search Tenant"
        assert result["url"] == f"/rooms/{room_id}#tenant-{tenant_id}"

    # Room, staff name/role/phone, vacate tenant/reason and documents.
    _, grouped = groups("101")
    assert grouped["rooms"]["results"][0]["url"] == f"/rooms/{room_id}"
    for query in ("Ravi", "cook", "76543"):
        _, grouped = groups(query)
        assert grouped["staff"]["count"] == 1, query
        assert grouped["staff"]["results"][0]["url"] == (
            f"/staff#staff-{staff_id}")
    _, grouped = groups("Job transfer")
    assert grouped["vacates"]["count"] == 1
    assert grouped["vacates"]["results"][0]["url"] == (
        f"/vacates#vacate-{notice_id}")
    for query, title in (("aadhaar", "Aadhaar Card"),
                         ("adhar", "Aadhaar Card"),
                         ("passport photo", "Passport Photo")):
        _, grouped = groups(query)
        assert grouped["documents"]["count"] == 1, query
        result = grouped["documents"]["results"][0]
        assert result["title"].startswith(title)
        assert result["url"].startswith("/documents/")
        assert result["url"].endswith("/view")

    # Payment by exact receipt, amount, method and reference.
    for query in ("001", "receipt 1", "#001", "7,000 UPI",
                  "TXNSEARCH123"):
        _, grouped = groups(query)
        assert grouped["payments"]["count"] == 1, query
        result = grouped["payments"]["results"][0]
        assert result["title"] == "Receipt 001 - Search Tenant"
        assert result["url"] == (
            f"/payments/{payment_id}/receipt-send")

    # Server-rendered grouped page, empty state and recent searches.
    page = client.get("/search", query_string={"q": "Search Tenant"})
    assert page.status_code == 200
    assert b"Search results" in page.data
    assert b"Tenants (1)" in page.data
    assert b"Payments &amp; receipts (1)" in page.data
    assert b"data-search-form" in page.data
    assert b"data-search-input" in page.data
    assert b"Recent searches" in page.data
    empty = client.get("/search", query_string={"q": "zzzz-no-match"})
    assert b"No results found." in empty.data
    start = client.get("/search")
    assert b"Start typing above to search everything" in start.data
    assert b"Search Tenant" in start.data  # recent chip
    client.post("/search/recent/clear", follow_redirects=True)
    cleared = client.get("/search")
    assert b"Recent searches" not in cleared.data

    # Live filtering JavaScript uses the JSON endpoint safely.
    script = client.get("/static/app.js").data
    assert b"data-search-form" in script
    assert b"searchJson" in script
    assert b"AbortController" in script
    assert b"textContent" in script

    # Account isolation: a different PG finds none of this data and
    # does not inherit the first account's recent searches.
    client.get("/search", query_string={"q": "Search Tenant"})
    signup(client, identifier="other-search@email.com",
           pg_name="Other Search PG")
    other_page = client.get("/search")
    assert b"Recent searches" not in other_page.data
    for query in ("Search Tenant", "TXNSEARCH123", "aadhaar", "Ravi"):
        data, _grouped = groups(query)
        assert data["total"] == 0, query


def test_search_everything_translations_and_language_page(client):
    from translations import TRANSLATIONS
    keys = {
        "search_everything", "search", "search_placeholder",
        "search_hint", "search_results", "search_no_results",
        "search_start", "recent_searches", "search_tenants",
        "search_rooms", "search_staff", "search_payments_receipts",
        "search_vacates", "search_documents", "search_open",
    }
    for language, labels in TRANSLATIONS.items():
        assert keys <= labels.keys(), language
        assert len(labels) == 308, language
    client.get("/demo")
    client.post("/language", data={"language": "hi"})
    page = client.get("/search", query_string={"q": "Rahul"})
    assert "सब कुछ खोजें".encode() in page.data
    assert "किरायेदार".encode() in page.data


def test_global_compact_scale_down(client):
    css = client.get("/static/style.css").data
    for marker in (b"Global compact scale-down",
                   b"--control-height: 40px",        # usable main tap target
                   b"body { font-size: 13.5px; }",   # phone base font
                   b"h1 { font-size: 17.5px",        # smaller headings
                   b".finance-card { flex-basis: 62%; }",
                   b".tenant-photo, .tenant-avatar { width: 40px; height: 40px; }",
                   b".tenant-grid { grid-template-columns: repeat(auto-fit, minmax(158px, 1fr)); }",
                   b".quick-columns { gap: 7px; grid-template-columns: repeat(2, 1fr); }",
                   b"min-height: 42px",              # Remind All / primary buttons
                   b"max-width: 320px"):             # smaller login card
        assert marker in css, marker
    # The compact scale is the last word: it comes after the dashboard rules.
    assert css.rindex(b"Global compact scale-down") > css.rindex(b"Compact aligned dashboard")


def test_small_friendly_sections(client):
    css = client.get("/static/style.css").data
    for marker in (b"Small friendly sections",
                   b"body { font-size: 13px; }",          # phone base font
                   b".chip-row .chip",                    # small filter chips
                   b".action-grid {",                     # tenant/staff actions
                   b"grid-template-columns: repeat(2, minmax(0, 1fr))",
                   b".compact-form-2",                    # short fields side by side
                   b".reminder-message",                  # small reminder cards
                   b".report-table strong",               # small reports amounts
                   b".settings-info p",                   # compact settings info
                   b".global-search input { min-height: 32px",
                   b".topbar nav a { min-height: 32px",
                   b"max-width: 308px"):                  # smaller login card
        assert marker in css, marker
    # The friendly-sections scale is the last word in the stylesheet.
    assert css.rindex(b"Small friendly sections") > css.rindex(
        b"Global compact scale-down")

    client.get("/demo")
    rooms = client.get("/rooms").data
    assert b"chip-row" in rooms and b"action-grid" in rooms
    assert b"Wrong room?" in rooms
    assert b"Added a room by mistake" not in rooms

    tenants = client.get("/tenants").data
    assert b"compact-form" in tenants and b"action-grid" in tenants
    assert b"Wrong tenant/room?" in tenants
    assert b"Added a tenant by mistake" not in tenants

    staff = client.get("/staff").data
    assert b"staff-actions" in staff and b"compact-form" in staff
    assert b"Rs 15,000" in staff and b"Rs 14,000 left" in staff

    reminders = client.get("/reminders").data
    assert b"chip-row" in reminders
    assert b"WhatsApp opens ready" in reminders
    assert b"Nothing is sent automatically on WhatsApp" not in reminders

    reports = client.get("/payments").data
    assert b"report-actions" in reports and b"report-table" in reports
    assert b"Paid by mistake?" in reports
    assert b"Marked someone paid by mistake" not in reports

    settings = client.get("/settings").data
    assert b"compact-form compact-form-2" in settings
    assert b"settings-info" in settings
    assert b"To configure free SMTP email" not in settings


def test_send_receipt_text_on_whatsapp_opens_tenant_chat(client):
    """Receipt panel: ONE Send receipt on WhatsApp button (text).

    Tap opens that tenant's wa.me chat with the receipt text ready.
    No PDF share button/flow in panel, Payments or payment history;
    PDF download in Reports/Payments stays.
    """
    from translations import TRANSLATIONS
    from utils import receipt_pdf_filename
    assert receipt_pdf_filename("003", "Nnnnn", "101") == \
        "Receipt_003_-_Nnnnn_-_101.pdf"
    for lang in TRANSLATIONS:
        for key in ("send_receipt_whatsapp", "manual_whatsapp_note",
                    "record_payment", "amount_received", "paid_date",
                    "payment_method", "payment_reference", "save_payment"):
            assert TRANSLATIONS[lang][key], (lang, key)
        assert "send_receipt_pdf_whatsapp" not in TRANSLATIONS[lang]

    signup(client)
    client.post("/rooms", data={"name": "101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    post_new_tenant(client, {
        "name": "Nnnnn", "phone": "9876543213",
        "phone_on_whatsapp": "1", "email": "nnnnn@email.com",
        "room_id": latest_id(client, "rooms"), "rent": 7000,
        "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)

    page = client.get(f"/payments/{payment_id}/receipt-send")
    assert page.data.count(b"Send receipt on WhatsApp") == 1
    assert b"wa.me/919876543213?text=" in page.data
    assert b"Receipt%20No%3A%20001" in page.data
    assert b"Amount%20paid%3A%20Rs%207%2C000" in page.data
    assert b"receipt-actions" in page.data
    assert b">Done</a>" in page.data
    for gone in (b"Share receipt PDF", b"data-share-receipt-pdf",
                 b"Open WhatsApp", b"Download PDF", b"Share PDF instead",
                 b"Copy receipt", b"Send by email",
                 b"Download receipt PDF", b"mailto:"):
        assert gone not in page.data, gone

    # Payments list and tenant payment-history popup: text button too,
    # and PDF download stays in Payments/Reports.
    month = date.today().strftime("%Y-%m")
    payments = client.get(f"/payments?month={month}")
    assert b"Send receipt on WhatsApp" in payments.data
    assert b"wa.me/919876543213?text=" in payments.data
    assert b"Share receipt PDF" not in payments.data
    assert b"Download receipt PDF" in payments.data
    tenants = client.get("/tenants")
    assert b"Send receipt on WhatsApp" in tenants.data
    assert b"wa.me/919876543213?text=" in tenants.data
    assert b"Share receipt PDF" not in tenants.data
    dashboard = client.get("/dashboard").data
    assert b"Full amount" not in dashboard
    assert b"Half amount" not in dashboard

    # Receipt PDF download itself still works (Reports).
    pdf = client.get(f"/payments/{payment_id}/receipt.pdf")
    assert pdf.mimetype == "application/pdf"
    assert "Receipt_001_-_Nnnnn_-_101.pdf" in \
        pdf.headers["Content-Disposition"]
    assert pdf.data.startswith(b"%PDF-1.4")

    # No PDF share-sheet JS left.
    js = client.get("/static/app.js").data
    assert b"navigator.share" not in js
    assert b"data-share-receipt-pdf" not in js


def test_receipt_text_whatsapp_number_selection(client):
    """Separate WhatsApp number wins; no WhatsApp = no wa.me button."""
    signup(client)
    client.post("/rooms", data={"name": "101", "floor": "1st",
                                "capacity": 2, "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    post_new_tenant(client, {
        "name": "Separate", "phone": "9876543213",
        "whatsapp_phone": "9876543299", "room_id": room_id,
        "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)
    page = client.get(f"/payments/{payment_id}/receipt-send").data
    assert b"Send receipt on WhatsApp" in page
    assert b"wa.me/919876543299?text=" in page
    assert b"wa.me/919876543213" not in page

    post_new_tenant(client, {
        "name": "NoWhats", "phone": "9876543214",
        "whatsapp_phone": "", "room_id": room_id,
        "rent": 7000, "deposit": 0, "joining_date": "2026-12-01"},
        follow_redirects=True)
    payment_id = pay_and_get_payment_id(client)
    page = client.get(f"/payments/{payment_id}/receipt-send").data
    assert b"Not on WhatsApp" in page
    assert b"wa.me/" not in page
    assert b"Send receipt on WhatsApp" not in page
    assert b"Share receipt PDF" not in page


def test_quick_view_paid_unpaid_tappable_lists(client):
    """Quick View Paid/Unpaid headings tap to filtered tenant lists."""
    signup(client)
    client.post("/rooms", data={"name": "101", "capacity": 3,
                                "default_rent": 7000})
    room_id = latest_id(client, "rooms")
    for name, phone in (("Paid Person", "9876543213"),
                        ("Unpaid Person", "9876543214")):
        post_new_tenant(client, {
            "name": name, "phone": phone, "phone_on_whatsapp": "1",
            "room_id": room_id, "rent": 7000, "deposit": 0,
            "joining_date": "2026-12-01"}, follow_redirects=True)
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    paid_id = conn.execute(
        "SELECT id FROM tenants WHERE name = 'Paid Person'").fetchone()[0]
    conn.close()
    month = date.today().strftime("%Y-%m")
    client.post("/pay", data={"tenant_id": paid_id, "month": month,
                              "amount": 7000}, follow_redirects=True)
    dashboard = client.get(f"/dashboard?month={month}")
    assert (f'href="/dashboard/quick-view?status=paid&amp;month={month}"'
            .encode() in dashboard.data
            or f'href="/dashboard/quick-view?status=paid&month={month}"'
            .encode() in dashboard.data)
    assert b"quick-view-link" in dashboard.data
    assert b"status=unpaid" in dashboard.data

    paid_page = client.get(
        f"/dashboard/quick-view?status=paid&month={month}")
    assert b"Paid tenants (1)" in paid_page.data
    assert b"Paid Person" in paid_page.data
    assert b"Unpaid Person" not in paid_page.data
    assert b"Remind To Pay" not in paid_page.data

    unpaid_page = client.get(
        f"/dashboard/quick-view?status=unpaid&month={month}")
    assert b"Unpaid tenants (1)" in unpaid_page.data
    assert b"Unpaid Person" in unpaid_page.data
    assert b"Paid Person" not in unpaid_page.data
    assert b"Still to pay: Rs 7,000" in unpaid_page.data
    assert b"Remind To Pay" in unpaid_page.data
    assert b"wa.me/919876543214" in unpaid_page.data
    # Bad status goes back to dashboard, never a mixed list.
    bad = client.get("/dashboard/quick-view?status=all",
                     follow_redirects=True)
    assert b"Quick View" in bad.data


def test_record_payment_paid_date_method_equal_columns(client):
    """Paid date + Payment method: equal aligned columns, no overlap,
    and the chosen date/method are saved on the payment."""
    signup(client)
    add_room_and_tenant(client)
    month = date.today().strftime("%Y-%m")
    dashboard = client.get(f"/dashboard?month={month}")
    for marker in (b"Record payment", b"Amount received (Rs)",
                   b"Paid date", b"Payment method", b"Save payment",
                   b'class="payment-date-method"',
                   b'name="paid_on" type="date"',
                   b'name="method"', b"Full amount", b"Half"):
        if marker in (b"Full amount", b"Half"):
            assert marker not in dashboard.data
        else:
            assert marker in dashboard.data, marker
    assert f'value="{date.today().isoformat()}"'.encode() in dashboard.data
    css = client.get("/static/style.css").data
    assert b".payment-date-method" in css
    assert b"grid-template-columns: repeat(2, minmax(0, 1fr))" in css
    assert b".payment-date-method > label, .joining-due-row > label { min-width: 0;" in css
    assert b".payment-date-method input" in css
    assert b"min-width: 0; max-width: 100%; min-height: 38px" in css

    response = client.post("/pay", data={
        "tenant_id": latest_id(client, "tenants"), "month": month,
        "amount": 7000, "paid_on": "2026-12-05", "method": "Cash",
        "reference": "CASH1"}, follow_redirects=True)
    # Helper tenant has no WhatsApp ticked: no wa.me button shown.
    assert b"Not on WhatsApp" in response.data
    assert b"Share receipt PDF" not in response.data
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    row = conn.execute(
        "SELECT paid_on, method, reference FROM payments "
        "ORDER BY id DESC LIMIT 1").fetchone()
    conn.close()
    assert row == ("2026-12-05", "Cash", "CASH1")


def test_room_rent_per_person_autofills_tenant_and_paid_amount(client):
    """Room rent/bed fills tenant rent; paid amount fills by room.

    Joining date + Personal due day sit in equal non-overlap columns.
    """
    signup(client)
    client.post("/rooms", data={"name": "101", "capacity": 2,
                                "default_rent": 6500})
    room101 = latest_id(client, "rooms")
    client.post("/rooms", data={"name": "102", "capacity": 2,
                                "default_rent": 8000})
    page = client.get("/tenants").data
    assert b'data-rent-per-person="6500"' in page
    assert b'data-rent-per-person="8000"' in page
    assert b"data-room-rent-select" in page
    assert b"data-autofill-rent" in page
    assert b"data-room-rent-input" in page
    # First room's per-person rent pre-filled in Monthly rent.
    assert b'value="6500"' in page
    # Joining date / Personal due equal-column row, no overlap.
    assert b'class="joining-due-row"' in page
    assert b"Personal due day" in page
    assert b'name="personal_due_day"' in page
    css = client.get("/static/style.css").data
    assert b".joining-due-row" in css
    assert b"grid-template-columns: repeat(2, minmax(0, 1fr))" in css
    js = client.get("/static/app.js").data
    assert b"data-room-rent-select" in js
    assert b"rentPerPerson" in js

    # Rent left blank -> room rent per person saved; personal due saved.
    post_new_tenant(client, {
        "name": "Auto Rent", "phone": "9876543213",
        "phone_on_whatsapp": "1", "room_id": room101, "rent": "",
        "deposit": 0, "joining_date": "2026-12-01",
        "personal_due_day": "10"}, follow_redirects=True)
    import sqlite3
    conn = sqlite3.connect(client.application.config["DATABASE"])
    row = conn.execute(
        "SELECT rent, personal_due_day FROM tenants "
        "WHERE name = 'Auto Rent'").fetchone()
    conn.close()
    assert row == (6500, 10)

    # Record payment amount auto-filled with room rent balance.
    month = date.today().strftime("%Y-%m")
    dashboard = client.get(f"/dashboard?month={month}").data
    assert b'name="amount" type="number" min="1" max="6500"' in dashboard
    assert b'value="6500" required' in dashboard


def test_healthz_for_hosting(client):
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.get_json() == {"status": "ok"}
    # Secure session-cookie defaults for the hosted version.
    assert client.application.config["SESSION_COOKIE_HTTPONLY"] is True
    assert client.application.config["SESSION_COOKIE_SAMESITE"] == "Lax"
