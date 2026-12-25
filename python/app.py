"""PG Rent Manager - a Python (Flask + SQLite) web app for PG owners.

Run it:
    pip install -r requirements.txt
    python app.py
Then open http://127.0.0.1:5000

Problem it solves: a PG owner with many rooms gets confused about which
person has paid rent and which has not. This app tracks room-wise,
person-wise rent, marks paid/pending/overdue, and prepares reminders:
on the 1st for everyone, and after the due date only for unpaid tenants.
"""
import csv
import io
import os
import re
import shutil
import smtplib
import ssl
import uuid
import zipfile
from email.message import EmailMessage
from email.utils import parseaddr
from datetime import date, datetime, timedelta
from functools import wraps

from flask import (Flask, Response, flash, g, jsonify, redirect,
                   render_template, request, send_file, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from translations import LANGUAGES, normalise_language, translate

from database import connect, init_db
from sms import PROVIDERS, PROVIDER_LABELS, send_sms, sms_status
from utils import (availability_summary, bed_available_from, current_month,
                   deposit_refund,
                   format_receipt_number, make_text_pdf, month_label,
                   parse_month, receipt_pdf_filename,
                   normalise_identifier,
                   normalise_phone, payment_status, reminder_kind,
                   reminder_message, reminder_recipients, shift_month,
                   email_link, normalise_email, receipt_message,
                   sms_link, tel_link, validate_password, vacate_message,
                   whatsapp_link, whatsapp_number_for)

DEMO_IDENTIFIER = "demo@sunrisepg.in"


def create_app(db_path=None, testing=False, upload_folder=None):
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-only-change-me")
    app.config["DATABASE"] = db_path or os.environ.get("DATABASE_PATH") or os.path.join(
        os.path.dirname(__file__), "pg_rent_manager.db")
    os.makedirs(os.path.dirname(os.path.abspath(app.config["DATABASE"])),
                exist_ok=True)
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # Set COOKIE_SECURE=1 on the HTTPS hosted version.
    app.config["SESSION_COOKIE_SECURE"] = (
        os.environ.get("COOKIE_SECURE", "").lower() in ("1", "true", "yes"))
    app.config["TESTING"] = testing
    # Tests may pin "today" (date or ISO string) to verify date-aware
    # vacate/availability rules with fixed dates such as 20/21 Dec.
    app.config["TODAY_OVERRIDE"] = None
    # Tenant Aadhaar Card / Passport Photo files are stored
    # scoped by account/tenant: uploads/<account_id>/<tenant_id>/<file>.
    # They are only ever served after an account-ownership check.
    app.config["UPLOAD_FOLDER"] = upload_folder or os.environ.get(
        "UPLOAD_FOLDER") or os.path.join(
            os.path.dirname(os.path.abspath(app.config["DATABASE"])),
            "uploads")
    app.config["MAX_CONTENT_LENGTH"] = 42 * 1024 * 1024  # 20 MB each + form overhead
    init_db(app.config["DATABASE"])
    seed_demo(app.config["DATABASE"], app.config["UPLOAD_FOLDER"])

    # ---------- database + login helpers ----------
    def db():
        if "db" not in g:
            g.db = connect(app.config["DATABASE"])
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        conn = g.pop("db", None)
        if conn is not None:
            conn.close()

    def today():
        """Today's date, overridable in tests via TODAY_OVERRIDE."""
        override = app.config.get("TODAY_OVERRIDE")
        if callable(override):
            override = override()
        if isinstance(override, datetime):
            return override.date()
        if isinstance(override, date):
            return override
        if isinstance(override, str) and override.strip():
            try:
                return date.fromisoformat(override.strip())
            except ValueError:
                pass
        return date.today()

    def current_account():
        account_id = session.get("account_id")
        if not account_id:
            return None
        return db().execute(
            "SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()

    def login_required(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            if current_account() is None:
                return redirect(url_for("welcome"))
            return view(*args, **kwargs)
        return wrapped

    def current_language():
        """Selected UI language: session choice wins, then the account's
        saved language, then English. Remembered across visits."""
        if session.get("language"):
            return normalise_language(session["language"])
        account = current_account()
        if account is not None:
            try:
                return normalise_language(account["language"])
            except (IndexError, KeyError):
                pass
        return "en"

    @app.context_processor
    def inject_account():
        lang = current_language()
        return {"account": current_account(), "lang": lang,
                "languages": LANGUAGES,
                "t": lambda key: translate(lang, key)}

    @app.route("/healthz")
    def healthz():
        """Hosting health check: no login, no tenant data."""
        return jsonify(status="ok")

    @app.route("/language", methods=["POST"])
    def set_language():
        lang = normalise_language(request.form.get("language", "en"))
        session.permanent = True
        session["language"] = lang
        account = current_account()
        if account is not None:
            db().execute("UPDATE accounts SET language = ? WHERE id = ?",
                         (lang, account["id"]))
            db().commit()
        return redirect(request.referrer or url_for("welcome"))

    @app.errorhandler(413)
    def file_too_large(_error):
        flash("File is too large. Maximum size is 20 MB for each document.")
        return redirect(request.referrer or url_for("tenants"))

    # ---------- manual WhatsApp + email sending ----------
    # WhatsApp is FULL MANUAL: buttons open wa.me with the message
    # ready and the owner presses Send in WhatsApp. There is no
    # WhatsApp API/direct/automatic sending and no token settings.
    # Email is optional: if SMTP environment variables are configured
    # on the server, receipts/reminders can be emailed automatically
    # (free with e.g. a Gmail app password); otherwise a mailto
    # "Send by email" button is shown and email is honestly not sent
    # until the owner presses Send in their mail app.
    SMTP_ENV_VARS = ("SMTP_HOST", "SMTP_PORT", "SMTP_USER",
                     "SMTP_PASSWORD", "SMTP_FROM")

    def smtp_status():
        """SMTP connection status; secret values are never shown."""
        missing = [name for name in SMTP_ENV_VARS
                   if not os.environ.get(name)]
        return {"configured": not missing, "missing": missing}

    def send_email_message(to_email, subject, body):
        """Send one email through the configured SMTP server.

        Raises RuntimeError with a safe reason on failure; callers
        only mark email sent after this returns without error.
        """
        status = smtp_status()
        if not status["configured"]:
            raise RuntimeError("SMTP email is not configured")
        host = os.environ["SMTP_HOST"]
        try:
            port = int(os.environ["SMTP_PORT"])
        except ValueError:
            raise RuntimeError("SMTP_PORT must be a number")
        user = os.environ["SMTP_USER"]
        password = os.environ["SMTP_PASSWORD"]
        sender = os.environ["SMTP_FROM"]
        message = EmailMessage()
        message["From"] = sender
        message["To"] = to_email
        message["Subject"] = subject
        message.set_content(body)
        envelope_from = parseaddr(sender)[1] or user
        use_ssl = (os.environ.get("SMTP_USE_SSL", "").lower()
                   in ("1", "true", "yes") or port == 465)
        use_tls = (os.environ.get("SMTP_USE_TLS", "true").lower()
                   not in ("0", "false", "no"))
        try:
            if use_ssl:
                server = smtplib.SMTP_SSL(
                    host, port, timeout=20,
                    context=ssl.create_default_context())
            else:
                server = smtplib.SMTP(host, port, timeout=20)
            with server:
                if use_tls and not use_ssl:
                    server.starttls(context=ssl.create_default_context())
                server.login(user, password)
                server.send_message(
                    message, from_addr=envelope_from, to_addrs=[to_email])
        except Exception as error:
            raise RuntimeError(f"SMTP email failed: {error}") from error

    def email_checklist(row, subject, body, lang="en"):
        """Email result: auto-send via SMTP if configured, else mailto."""
        email = normalise_email(row.get("email")) or ""
        if not email:
            return {"channel": "Email", "status": "missing",
                    "detail": "No tenant email added, so no email was "
                              "sent. Add email in Edit tenant if needed.",
                    "link": "", "link_label": ""}
        link = email_link(email, subject, body)
        if smtp_status()["configured"]:
            try:
                send_email_message(email, subject, body)
                return {"channel": "Email", "status": "sent",
                        "detail": f"Email sent automatically to {email}.",
                        "link": "", "link_label": ""}
            except Exception as error:
                return {"channel": "Email", "status": "failed",
                        "detail": f"{error}. Email was not sent; use "
                                  "Send by email to send it manually.",
                        "link": link,
                        "link_label": translate(lang, "send_by_email")}
        return {"channel": "Email", "status": "ready",
                "detail": "SMTP email is not configured, so email was "
                          "not sent automatically. Tap Send by email "
                          "and press Send in your mail app.",
                "link": link,
                "link_label": translate(lang, "send_by_email")}

    def manual_whatsapp_or_fallback(row, message, lang="en"):
        """Manual WhatsApp checklist (SMS fallback if no WhatsApp).

        The button only opens WhatsApp/SMS with the message ready;
        the owner presses Send. Nothing is sent automatically here.
        """
        whatsapp_number = whatsapp_number_for(row)
        if whatsapp_number:
            return [{
                "channel": "WhatsApp", "status": "ready",
                "detail": "Tap the button: WhatsApp opens with the "
                          "message ready. Press Send in WhatsApp.",
                "link": whatsapp_link(whatsapp_number, message),
                "link_label": translate(lang, "send_on_whatsapp")}]
        if sms_link(row.get("phone"), message):
            return [{
                "channel": "SMS", "status": "ready",
                "detail": "Tenant is not on WhatsApp, so SMS is used "
                          "instead. Tap to open the SMS app with the "
                          "message ready, or call / copy below.",
                "link": sms_link(row.get("phone"), message),
                "link_label": translate(lang, "send_sms")}]
        return [{
            "channel": "WhatsApp / SMS", "status": "missing",
            "detail": "No valid 10-digit phone number for this tenant. "
                      "Add one in Edit tenant, or copy the message below.",
            "link": "", "link_label": ""}]

    # ---------- automatic message ----------
    # One button in Reminders. SMSGate (free, owner Android + SIM)
    # is the hidden default; credentials live only in server env.
    def account_sms_settings(account, template_kind="reminder"):
        settings = dict(account)
        if not settings.get("sms_provider") or \
                settings["sms_provider"] == "off":
            settings["sms_provider"] = "smsgate_cloud"
        settings["template_id"] = (
            account["sms_receipt_template_id"]
            if template_kind == "receipt"
            else account["sms_reminder_template_id"]) or ""
        return settings

    def sms_transport():
        """Injectable in tests via app.config['SMS_TRANSPORT']."""
        return app.config.get("SMS_TRANSPORT")

    def reminder_sms_variables(account, row, month):
        due = effective_due_day(account, row)
        return [account["pg_name"], month_label(month, "en"),
                f"{row['balance']:,}", f"{due:02d} {month_label(month, 'en')}"]

    def send_reminder_sms(account, row, month, kind):
        """One automatic reminder SMS to an unpaid tenant."""
        message = reminder_message(
            row, account["pg_name"], month,
            effective_due_day(account, row), kind,
            lang=current_language())
        return send_sms(
            account_sms_settings(account, "reminder"), row.get("phone"),
            message, reminder_sms_variables(account, row, month),
            transport=sms_transport())

    def send_automatic_reminder_sms(account, month, kind, log=True):
        """SMS every pending tenant once; paid tenants are excluded.

        Returns (sent, failed, skipped) counts with per-tenant notes.
        With log=True each success is recorded in sms_log so the daily
        job can never send the same tenant the same reminder twice in
        one day.
        """
        rows = reminder_recipients(tenant_rows(account, month), kind)
        sent, failed, skipped, notes = 0, 0, 0, []
        for row in rows:
            if log:
                already = db().execute(
                    """SELECT id FROM sms_log WHERE account_id = ?
                       AND tenant_id = ? AND month = ? AND kind = ?
                       AND sent_on = ? AND status = 'sent'""",
                    (account["id"], row["id"], month, kind,
                     today().isoformat())).fetchone()
                if already:
                    skipped += 1
                    continue
            try:
                note = send_reminder_sms(account, row, month, kind)
                sent += 1
                notes.append(f"{row['name']}: {note}")
                if log:
                    db().execute(
                        """INSERT OR IGNORE INTO sms_log
                           (account_id, tenant_id, month, kind, sent_on,
                            status, note) VALUES (?, ?, ?, ?, ?, 'sent', ?)""",
                        (account["id"], row["id"], month, kind,
                         today().isoformat(), note))
            except Exception as error:
                failed += 1
                notes.append(f"{row['name']}: SMS not sent. {error}")
        db().commit()
        return {"sent": sent, "failed": failed, "skipped": skipped,
                "total_pending": len(rows), "notes": notes}

    # ---------- rent calculation ----------
    def effective_rent(tenant_rent, room_default_rent):
        """Tenant rent, else the room's rent per person/bed."""
        return tenant_rent or room_default_rent or 0

    def effective_due_day(account, row):
        """Tenant's personal due day, else the PG due day."""
        return (row.get("personal_due_day") if isinstance(row, dict)
                else None) or account["due_day"]

    def parse_personal_due_day(form):
        raw = (form.get("personal_due_day") or "").strip()
        if not raw:
            return None
        try:
            return min(max(int(raw), 1), 28)
        except ValueError:
            return None

    def tenant_rows(account, month):
        """One row per active tenant with rent, paid, balance and status."""
        tenants = db().execute(
            """SELECT t.*, r.name AS room_name,
                      r.default_rent AS room_default_rent FROM tenants t
               JOIN rooms r ON r.id = t.room_id
               WHERE t.account_id = ? AND t.active = 1
               ORDER BY r.name, t.name""", (account["id"],)).fetchall()
        rows = []
        for tenant in tenants:
            paid = db().execute(
                """SELECT COALESCE(SUM(amount), 0) AS total FROM payments
                   WHERE tenant_id = ? AND month = ?""",
                (tenant["id"], month)).fetchone()["total"]
            row = dict(tenant)
            row["paid"] = paid
            row["effective_rent"] = effective_rent(
                tenant["rent"], tenant["room_default_rent"])
            row["balance"] = max(row["effective_rent"] - paid, 0)
            row["status"] = payment_status(
                row["effective_rent"], paid, month,
                effective_due_day(account, row))
            row["whatsapp_number"] = whatsapp_number_for(row)
            rows.append(row)
        # Vacating badge: active vacate notice per tenant, if any.
        notices = {
            n["tenant_id"]: n["vacating_date"]
            for n in db().execute(
                """SELECT tenant_id, vacating_date FROM vacate_notices
                   WHERE account_id = ? AND status = 'active'""",
                (account["id"],)).fetchall()}
        for row in rows:
            row["vacating_date"] = notices.get(row["id"], "")
            available_from = bed_available_from(row["vacating_date"])
            row["bed_available_from"] = (
                available_from.isoformat() if available_from else "")
        return rows

    def selected_month():
        return request.args.get("month") or current_month(today())

    def room_availability(account):
        """Live beds/rooms availability for this account.

        Calculated from active rooms + active tenants on every request,
        so adding, removing (vacating), moving or adding back a tenant
        updates vacant beds immediately with no stale counter.
        """
        rows = [dict(r) for r in db().execute(
            """SELECT r.*, COUNT(t.id) AS occupied FROM rooms r
               LEFT JOIN tenants t ON t.room_id = r.id AND t.active = 1
               WHERE r.account_id = ? AND r.active = 1
               GROUP BY r.id ORDER BY r.name""",
            (account["id"],)).fetchall()]
        # Date-aware upcoming beds: a tenant vacating on 20 Dec still
        # occupies the bed on 20 Dec. It is NOT counted vacant yet;
        # it is shown separately as available from 21 Dec. Once
        # 21 Dec arrives, auto-complete (below) frees the bed and
        # the normal vacant count includes it.
        upcoming_by_room = {}
        for notice in db().execute(
                """SELECT n.vacating_date, t.id AS tenant_id,
                          t.name AS tenant_name, t.room_id
                   FROM vacate_notices n
                   JOIN tenants t ON t.id = n.tenant_id
                   WHERE n.account_id = ? AND n.status = 'active'
                     AND t.active = 1 AND n.vacating_date >= ?
                   ORDER BY n.vacating_date, t.name""",
                (account["id"], today().isoformat())).fetchall():
            available_from = bed_available_from(notice["vacating_date"])
            upcoming_by_room.setdefault(notice["room_id"], []).append({
                "tenant_id": notice["tenant_id"],
                "tenant_name": notice["tenant_name"],
                "vacating_date": notice["vacating_date"],
                "bed_available_from": (
                    available_from.isoformat() if available_from else ""),
            })
        for row in rows:
            row["upcoming_vacates"] = upcoming_by_room.get(row["id"], [])
        return availability_summary(rows)


    def payment_histories(account):
        """Payments grouped by tenant id, for the history popup.

        Tenants with no payments simply have no entry, so the popup
        shows "No payments yet" and still closes normally.
        """
        histories = {}
        for payment in db().execute(
                """SELECT p.*, t.name AS tenant_name, t.phone,
                          t.phone_on_whatsapp, t.whatsapp_phone,
                          r.name AS room_name
                   FROM payments p
                   JOIN tenants t ON t.id = p.tenant_id
                   JOIN rooms r ON r.id = t.room_id
                   WHERE p.account_id = ?
                   ORDER BY p.paid_on DESC, p.id DESC""",
                (account["id"],)):
            payment = dict(payment)
            payment["pdf_filename"] = receipt_pdf_filename(
                format_receipt_number(payment["receipt_number"]),
                payment["tenant_name"], payment["room_name"])
            details, _text = receipt_details(account, payment["id"])
            payment["whatsapp_url"] = (
                details["whatsapp_url"] if details else "")
            histories.setdefault(payment["tenant_id"], []).append(payment)
        return histories

    def parse_tenant_contact(form):
        """Read phone / WhatsApp fields. Returns (values, error).

        Phone numbers are stored as exactly 10 digits (a pasted +91 is
        removed). Anything longer, shorter, or not starting with 6-9 is
        rejected here as well as limited in the browser, so SMS/WhatsApp
        links always point at a real mobile number.
        """
        raw_phone = form.get("phone", "").strip()
        # "Same WhatsApp number as phone number" tick: when ticked the
        # WhatsApp field is hidden in the form and the phone number is
        # used for WhatsApp. Unticked, a different WhatsApp number may
        # be entered, or left blank for no WhatsApp. The old field name
        # phone_on_whatsapp is still accepted for compatibility.
        same_whatsapp = bool(form.get("same_whatsapp_as_phone")
                             or form.get("phone_on_whatsapp"))
        raw_whatsapp = "" if same_whatsapp else form.get(
            "whatsapp_phone", "").strip()
        phone_on_whatsapp = 1 if same_whatsapp else 0
        phone = normalise_phone(raw_phone) if raw_phone else ""
        if raw_phone and phone is None:
            return None, ("Tenant phone number must be exactly 10 digits "
                          "starting with 6, 7, 8 or 9.")
        whatsapp_phone = (normalise_phone(raw_whatsapp)
                          if raw_whatsapp else "")
        if raw_whatsapp and whatsapp_phone is None:
            return None, ("WhatsApp number must be exactly 10 digits "
                          "starting with 6, 7, 8 or 9, or left blank.")
        email = normalise_email(form.get("email", ""))
        if email is None:
            return None, ("Tenant email is not valid. Enter a correct "
                          "email or leave it blank.")
        return {
            "phone": phone or "",
            "phone_on_whatsapp": phone_on_whatsapp,
            "whatsapp_phone": whatsapp_phone or "",
            "email": email,
        }, None

    # ---------- welcome / account ----------
    @app.route("/")
    def welcome():
        if current_account() is not None:
            return redirect(url_for("dashboard"))
        return render_template("welcome.html")

    @app.route("/signup", methods=["POST"])
    def signup():
        owner_name = request.form.get("owner_name", "").strip()
        pg_name = request.form.get("pg_name", "").strip()
        identifier = normalise_identifier(request.form.get("identifier", ""))
        password = request.form.get("password", "")
        if not owner_name:
            flash("Please enter the owner name.")
        elif not pg_name:
            flash("Please enter your PG name.")
        elif identifier is None:
            flash("Enter a valid email ID or 10-digit phone number.")
        elif validate_password(password):
            flash(validate_password(password))
        else:
            existing = db().execute(
                "SELECT id FROM accounts WHERE identifier = ?",
                (identifier,)).fetchone()
            if existing:
                flash("Account already exists. Please login.")
            else:
                cursor = db().execute(
                    """INSERT INTO accounts
                       (owner_name, pg_name, identifier, password_hash,
                        language)
                       VALUES (?, ?, ?, ?, ?)""",
                    (owner_name, pg_name, identifier,
                     generate_password_hash(password), current_language()))
                db().commit()
                # A new account starts completely empty: the owner adds
                # rooms and tenants. No demo data is copied in.
                session.permanent = True
                session["account_id"] = cursor.lastrowid
                return redirect(url_for("dashboard"))
        return redirect(url_for("welcome"))

    @app.route("/login", methods=["POST"])
    def login():
        identifier = normalise_identifier(request.form.get("identifier", ""))
        password = request.form.get("password", "")
        account = None
        if identifier:
            account = db().execute(
                "SELECT * FROM accounts WHERE identifier = ?",
                (identifier,)).fetchone()
        if account and check_password_hash(account["password_hash"], password):
            session.permanent = True  # remembered until Logout
            session["account_id"] = account["id"]
            session["language"] = normalise_language(account["language"])
            return redirect(url_for("dashboard"))
        flash("Wrong email/phone or password. Please try again.")
        return redirect(url_for("welcome"))

    @app.route("/demo")
    def demo():
        account = db().execute(
            "SELECT * FROM accounts WHERE identifier = ?",
            (DEMO_IDENTIFIER,)).fetchone()
        session.permanent = True
        session["account_id"] = account["id"]
        if not session.get("language"):
            session["language"] = normalise_language(account["language"])
        return redirect(url_for("dashboard"))

    @app.route("/logout")
    def logout():
        lang = session.get("language")
        session.clear()
        if lang:
            session["language"] = lang  # language choice survives logout
        return redirect(url_for("welcome"))

    # ---------- dashboard ----------
    @app.route("/dashboard")
    @login_required
    def dashboard():
        account = current_account()
        month = selected_month()
        rows = tenant_rows(account, month)
        availability = room_availability(account)
        collected = sum(r["paid"] for r in rows)
        # This Month Total Saving counts staff salary only AFTER the
        # owner actually gives/pays it:
        #   saving = rent collection - staff money paid out this month
        # Paid out = advances already taken/given + the remaining
        # salary paid when that month is settled. Salary that is
        # still to pay is shown separately and is NOT deducted yet.
        # Example: collection Rs 14,500, salary Rs 15,000, nothing
        # given -> saving Rs 14,500, still to pay Rs 15,000. Advance
        # Rs 1,000 given -> saving Rs 13,500. Remaining Rs 14,000
        # paid/settled -> saving Rs -500.
        next_month_start = shift_month(month, 1) + "-01"
        settlements = {
            row["staff_id"]: dict(row)
            for row in db().execute(
                """SELECT staff_id, salary_amount, advances_total,
                          remaining_paid
                   FROM staff_salary_settlements
                   WHERE account_id = ? AND month = ?""",
                (account["id"], month)).fetchall()}
        advances_by_staff = {
            row["staff_id"]: row["total"]
            for row in db().execute(
                """SELECT staff_id, COALESCE(SUM(amount), 0) AS total
                   FROM staff_advances
                   WHERE account_id = ? AND month = ?
                   GROUP BY staff_id""",
                (account["id"], month)).fetchall()}
        staff_salary_total = 0
        staff_salary_paid_total = 0
        staff_salary_still_to_pay_total = 0
        for member in db().execute(
                "SELECT * FROM staff WHERE account_id = ?",
                (account["id"],)).fetchall():
            settlement = settlements.get(member["id"])
            advances_taken = advances_by_staff.get(member["id"], 0)
            if settlement:
                # Settled: advances already given plus the remaining
                # salary paid at settlement. The snapshot keeps this
                # correct even if salary is edited afterwards.
                salary_for_month = settlement["salary_amount"]
                paid_out = (settlement["advances_total"]
                            + settlement["remaining_paid"])
                still_to_pay = 0
            else:
                # Not settled: only advances actually given count as
                # paid. The unpaid balance stays out of saving.
                paid_out = advances_taken
                if (not member["joining_date"]
                        or member["joining_date"] < next_month_start):
                    salary_for_month = member["monthly_salary"]
                    still_to_pay = max(
                        salary_for_month - advances_taken, 0)
                else:
                    # Staff had not joined in the selected month, so
                    # there is no salary still to pay for that month.
                    salary_for_month = 0
                    still_to_pay = 0
            staff_salary_total += salary_for_month
            staff_salary_paid_total += paid_out
            staff_salary_still_to_pay_total += still_to_pay
        totals = {
            "expected": sum(r["effective_rent"] for r in rows),
            "collected": collected,
            "staff_salary_total": staff_salary_total,
            "staff_salary_paid_total": staff_salary_paid_total,
            "staff_salary_still_to_pay_total":
                staff_salary_still_to_pay_total,
            "total_saving": collected - staff_salary_paid_total,
            "pending": sum(r["balance"] for r in rows),
            "paid_count": sum(1 for r in rows if r["status"] == "paid"),
            "pending_count": sum(1 for r in rows if r["status"] != "paid"),
            "overdue_count": sum(1 for r in rows if r["status"] == "overdue"),
            "beds": availability["total_beds"],
            "tenants": len(rows),
            "staff_count": db().execute(
                "SELECT COUNT(*) AS n FROM staff WHERE account_id = ?",
                (account["id"],)).fetchone()["n"],
            "dues_count": sum(1 for r in rows if r["balance"] > 0),
        }
        # Quick View: paid tenants and unpaid tenants at a glance,
        # unpaid first by room/name with a Remind To Pay action each.
        quick_paid = [r for r in rows if r["balance"] <= 0]
        quick_unpaid = [r for r in rows if r["balance"] > 0]
        for row in quick_unpaid:
            message = reminder_message(
                row, account["pg_name"], month,
                effective_due_day(account, row),
                "overdue", lang=current_language())
            row["reminder_whatsapp"] = whatsapp_link(
                row["whatsapp_number"], message)
            row["reminder_sms"] = sms_link(row["phone"], message)
            row["reminder_email"] = email_link(
                row.get("email"),
                f"{account['pg_name']} - Rent reminder - "
                f"{month_label(month, 'en')}", message)
        # Room-wise view: every room is one card listing its tenants
        # with Paid / Still to pay status. There is no separate
        # "still pay" list and no separate room-wise list duplicating it.
        room_sections = []
        for room in availability["rooms"]:
            tenants = [r for r in rows if r["room_id"] == room["id"]]
            room_sections.append({
                **room, "tenants": tenants,
                "paid_count": sum(1 for r in tenants
                                   if r["status"] == "paid"),
                "still_to_pay_count": sum(1 for r in tenants
                                           if r["balance"] > 0),
                "still_to_pay_amount": sum(r["balance"] for r in tenants),
            })
        return render_template(
            "dashboard.html", rows=rows, rooms=availability["rooms"],
            room_sections=room_sections,
            upcoming_vacates=vacate_notice_rows(account, status="active"),
            today=today().isoformat(),
            quick_paid=quick_paid, quick_unpaid=quick_unpaid,
            availability=availability, totals=totals,
            histories=payment_histories(account),
            month=month, month_label=month_label(month, current_language()),
            prev_month=shift_month(month, -1), next_month=shift_month(month, 1))

    @app.route("/dashboard/quick-view")
    @login_required
    def quick_view_list():
        """Tappable Quick View Paid/Unpaid tenant list for a month."""
        account = current_account()
        month = canonical_month(selected_month())
        status = request.args.get("status", "")
        if status not in ("paid", "unpaid"):
            return redirect(url_for("dashboard", month=month))
        rows = tenant_rows(account, month)
        if status == "paid":
            tenants = [r for r in rows if r["balance"] <= 0]
        else:
            tenants = [r for r in rows if r["balance"] > 0]
            for row in tenants:
                message = reminder_message(
                    row, account["pg_name"], month,
                    effective_due_day(account, row),
                    "overdue", lang=current_language())
                row["reminder_whatsapp"] = whatsapp_link(
                    row["whatsapp_number"], message)
                row["reminder_sms"] = sms_link(row["phone"], message)
                row["reminder_email"] = email_link(
                    row.get("email"),
                    f"{account['pg_name']} - Rent reminder - "
                    f"{month_label(month, 'en')}", message)
        return render_template(
            "quick_view_list.html", tenants=tenants, status=status,
            month=month,
            month_label=month_label(month, current_language()))

    # ---------- rooms ----------
    @app.route("/rooms", methods=["GET", "POST"])
    @login_required
    def rooms():
        account = current_account()
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            capacity = int(request.form.get("capacity") or 1)
            if name:
                db().execute(
                    """INSERT INTO rooms (account_id, name, floor, capacity, default_rent)
                       VALUES (?, ?, ?, ?, ?)""",
                    (account["id"], name, request.form.get("floor", ""),
                     max(capacity, 1), int(request.form.get("default_rent") or 0)))
                db().commit()
                flash(f"Room {name} added.")
            return redirect(url_for("rooms"))
        availability = room_availability(account)
        available_only = request.args.get("available") == "1"
        room_rows = [r for r in availability["rooms"]
                     if r["is_available"] or r["has_upcoming_bed"]
                     or not available_only]
        return render_template(
            "rooms.html", rooms=room_rows, availability=availability,
            available_only=available_only)

    @app.route("/availability")
    @login_required
    def availability():
        """Beds/rooms available: vacant beds per room + share text."""
        account = current_account()
        summary = room_availability(account)
        # Default: only rooms with vacant beds. ?available=0 shows all.
        available_only = request.args.get("available", "1") != "0"
        # Available now, plus full rooms where a bed becomes
        # available from the day after a vacating date.
        room_rows = [r for r in summary["rooms"]
                     if r["is_available"] or r["has_upcoming_bed"]
                     or not available_only]
        return render_template(
            "availability.html", rooms=room_rows, availability=summary,
            available_only=available_only)

    @app.route("/rooms/<int:room_id>")
    @login_required
    def room_detail(room_id):
        """Clicking a room (e.g. 101) shows who all are in that room."""
        account = current_account()
        summary = room_availability(account)
        room = next((r for r in summary["rooms"] if r["id"] == room_id), None)
        if room is None:
            flash("Room not found.")
            return redirect(url_for("rooms"))
        month = selected_month()
        rows = [r for r in tenant_rows(account, month)
                if r["room_id"] == room_id]
        enrich_rows_with_documents(account, rows)
        room = {**room,
                "paid_count": sum(1 for r in rows if r["status"] == "paid"),
                "still_to_pay_count": sum(1 for r in rows if r["balance"] > 0),
                "still_to_pay_amount": sum(r["balance"] for r in rows)}
        all_rooms = db().execute(
            "SELECT * FROM rooms WHERE account_id = ? AND active = 1 "
            "ORDER BY name", (account["id"],)).fetchall()
        return render_template(
            "room_detail.html", room=room, rows=rows, rooms=all_rooms,
            empty_beds=list(range(room["vacant"])),
            histories=payment_histories(account),
            today=today().isoformat(),
            month=month, month_label=month_label(month, current_language()),
            prev_month=shift_month(month, -1),
            next_month=shift_month(month, 1))

    @app.route("/rooms/<int:room_id>/edit", methods=["POST"])
    @login_required
    def edit_room(room_id):
        """Correct a room added by mistake (name, floor, beds, rent)."""
        account = current_account()
        room = db().execute(
            "SELECT * FROM rooms WHERE id = ? AND account_id = ?",
            (room_id, account["id"])).fetchone()
        if room is None:
            flash("Room not found.")
            return redirect(url_for("rooms"))
        name = request.form.get("name", "").strip()
        capacity = max(int(request.form.get("capacity") or 1), 1)
        occupied = db().execute(
            "SELECT COUNT(*) AS n FROM tenants WHERE room_id = ? AND active = 1",
            (room_id,)).fetchone()["n"]
        if not name:
            flash("Room name cannot be empty.")
        elif capacity < occupied:
            flash(f"{room['name']} already has {occupied} tenant(s), so beds "
                  f"cannot be less than {occupied}. Remove or move a tenant first.")
        else:
            db().execute(
                """UPDATE rooms SET name = ?, floor = ?, capacity = ?,
                   default_rent = ? WHERE id = ? AND account_id = ?""",
                (name, request.form.get("floor", ""), capacity,
                 int(request.form.get("default_rent") or 0),
                 room_id, account["id"]))
            db().commit()
            flash(f"Room updated: {name}.")
        return redirect(url_for("rooms"))

    @app.route("/rooms/<int:room_id>/delete", methods=["POST"])
    @login_required
    def delete_room(room_id):
        """Remove a room added by mistake. Blocked while tenants live in it."""
        account = current_account()
        room = db().execute(
            "SELECT * FROM rooms WHERE id = ? AND account_id = ?",
            (room_id, account["id"])).fetchone()
        if room is None:
            flash("Room not found.")
            return redirect(url_for("rooms"))
        tenants_inside = db().execute(
            """SELECT name FROM tenants
               WHERE room_id = ? AND account_id = ? AND active = 1
               ORDER BY name""", (room_id, account["id"])).fetchall()
        if tenants_inside:
            names = ", ".join(t["name"] for t in tenants_inside)
            flash(f"Cannot remove {room['name']}: {len(tenants_inside)} "
                  f"tenant(s) still live there ({names}). "
                  "Remove or move them to another room first, then remove the room.")
        else:
            # Soft-remove: hide the room, keep old payment history readable.
            db().execute(
                "UPDATE rooms SET active = 0 WHERE id = ? AND account_id = ?",
                (room_id, account["id"]))
            db().commit()
            flash(f"Room removed: {room['name']}.")
        return redirect(url_for("rooms"))


    # ---------- tenant documents (inside Add/Edit tenant forms) ----------
    # Documents are added only while adding or editing a tenant; there
    # is no separate Documents button/page. Files live under
    # uploads/<account_id>/<tenant_id>/ and are served only after an
    # account-ownership check.
    # Only two uploads, each with its own field in Add/Edit tenant:
    # Aadhaar Card and Passport Photo. No generic document upload.
    DOCUMENT_FIELDS = {"aadhaar_card": "aadhaar",
                       "passport_photo": "passport_photo"}
    DOCUMENT_EXTENSIONS = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                           ".png": "image/png", ".webp": "image/webp",
                           ".pdf": "application/pdf"}
    MAX_DOCUMENT_BYTES = 20 * 1024 * 1024

    def document_path(account_id, tenant_id, stored_name):
        return os.path.join(app.config["UPLOAD_FOLDER"], str(account_id),
                            str(tenant_id), stored_name)

    def valid_document_content(extension, head):
        """Magic-byte check so a renamed file cannot sneak through."""
        if extension in (".jpg", ".jpeg"):
            return head.startswith(b"\xff\xd8\xff")
        if extension == ".png":
            return head.startswith(b"\x89PNG")
        if extension == ".webp":
            return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
        if extension == ".pdf":
            return head.startswith(b"%PDF")
        return False

    def parse_document_uploads():
        """Validate Aadhaar Card / Passport Photo chosen in the form.

        Returns (documents, error). Aadhaar Card may be image or PDF;
        Passport Photo must be an image. Nothing is saved unless every
        chosen file is valid, keeping tenant + documents consistent.
        Whether both required files are present (new uploads, plus any
        already stored when editing) is checked by the caller.
        """
        documents = []
        for field, doc_type in DOCUMENT_FIELDS.items():
            upload = request.files.get(field)
            if upload is None or not upload.filename:
                continue
            original_name = secure_filename(upload.filename)
            extension = os.path.splitext(original_name)[1].lower()
            if extension not in DOCUMENT_EXTENSIONS:
                return None, ("Only image (JPG, PNG, WebP) or PDF "
                              "documents are allowed.")
            if doc_type == "passport_photo" and extension == ".pdf":
                return None, ("Passport Photo must be an image "
                              "(JPG, PNG or WebP), not a PDF.")
            data = upload.read(MAX_DOCUMENT_BYTES + 1)
            if len(data) > MAX_DOCUMENT_BYTES:
                label = translate(current_language(),
                                  "aadhaar_card" if doc_type == "aadhaar"
                                  else "passport_photo")
                return None, translate(
                    current_language(), "document_too_large").format(
                        label=label)
            if not valid_document_content(extension, data[:16]):
                return None, ("That file does not look like a real image "
                              "or PDF. Please upload the original file.")
            documents.append({
                "doc_type": doc_type, "original_name": original_name,
                "extension": extension, "data": data,
                "content_type": DOCUMENT_EXTENSIONS[extension]})
        return documents, None

    # Both files are mandatory: a tenant is not added without an
    # Aadhaar Card AND a Passport Photo. When editing, files already
    # stored count, so the owner only uploads what is missing.
    REQUIRED_DOCUMENT_TYPES = ("aadhaar", "passport_photo")

    def missing_required_documents(documents, existing_types=()):
        """Labels of required files neither uploaded nor already stored."""
        present = set(existing_types) | {d["doc_type"] for d in documents}
        lang = current_language()
        labels = {"aadhaar": translate(lang, "aadhaar_card"),
                  "passport_photo": translate(lang, "passport_photo")}
        return [labels[doc_type] for doc_type in REQUIRED_DOCUMENT_TYPES
                if doc_type not in present]

    def existing_document_types(account, tenant_id):
        """Required-file types already stored for this tenant.

        Older "photo" uploads count as Passport Photo and any older
        agreement/other file counts under Aadhaar Card, matching how
        Edit tenant lists them.
        """
        types = set()
        for doc in db().execute(
                """SELECT doc_type FROM tenant_documents
                   WHERE account_id = ? AND tenant_id = ?""",
                (account["id"], tenant_id)).fetchall():
            types.add("passport_photo"
                      if doc["doc_type"] in ("passport_photo", "photo")
                      else "aadhaar")
        return types

    def documents_required_error(key, missing):
        return translate(current_language(), key).format(
            missing=", ".join(missing))

    def save_tenant_documents(account, tenant_id, documents):
        for document in documents:
            stored_name = uuid.uuid4().hex + document["extension"]
            folder = os.path.join(app.config["UPLOAD_FOLDER"],
                                  str(account["id"]), str(tenant_id))
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, stored_name), "wb") as fh:
                fh.write(document["data"])
            db().execute(
                """INSERT INTO tenant_documents
                   (account_id, tenant_id, doc_type, original_name,
                    stored_name, content_type, size_bytes, is_demo)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (account["id"], tenant_id, document["doc_type"],
                 document["original_name"], stored_name,
                 document["content_type"], len(document["data"]),
                 1 if account["is_demo"] else 0))

    def documents_by_tenant(account):
        grouped = {}
        for doc in db().execute(
                """SELECT * FROM tenant_documents WHERE account_id = ?
                   ORDER BY uploaded_at DESC, id DESC""",
                (account["id"],)).fetchall():
            grouped.setdefault(doc["tenant_id"], []).append(doc)
        return grouped

    def enrich_rows_with_documents(account, rows):
        """Attach Aadhaar/Passport files + passport thumbnail to rows."""
        grouped = documents_by_tenant(account)
        for row in rows:
            docs = grouped.get(row["id"], [])
            row["documents"] = docs
            # Older "photo" uploads count as Passport Photo; any older
            # agreement/other file stays visible under Aadhaar Card so
            # nothing already stored becomes unreachable.
            row["passport_documents"] = [
                d for d in docs
                if d["doc_type"] in ("passport_photo", "photo")]
            row["aadhaar_documents"] = [
                d for d in docs
                if d["doc_type"] not in ("passport_photo", "photo")]
            # Thumbnail only for a real image passport photo.
            row["passport_photo"] = next(
                (d for d in row["passport_documents"]
                 if (d["content_type"] or "").startswith("image/")), None)
        return rows

    # ---------- tenants ----------
    def room_has_space(room_id, exclude_tenant_id=None):
        room = db().execute("SELECT * FROM rooms WHERE id = ?", (room_id,)).fetchone()
        if room is None or not room["active"]:
            return False
        query = "SELECT COUNT(*) AS n FROM tenants WHERE room_id = ? AND active = 1"
        params = [room_id]
        if exclude_tenant_id:
            query += " AND id != ?"
            params.append(exclude_tenant_id)
        occupied = db().execute(query, params).fetchone()["n"]
        return occupied < room["capacity"]

    def room_full_message(room_id):
        """Full-room message, naming when a vacating bed frees up.

        A tenant vacating 20 Dec blocks a replacement through
        20 Dec; the bed can be given only from 21 Dec.
        """
        notice = db().execute(
            """SELECT n.vacating_date, t.name AS tenant_name
               FROM vacate_notices n
               JOIN tenants t ON t.id = n.tenant_id
               WHERE t.room_id = ? AND t.active = 1
                 AND n.status = 'active' AND n.vacating_date >= ?
               ORDER BY n.vacating_date, t.name LIMIT 1""",
            (room_id, today().isoformat())).fetchone()
        if notice:
            available_from = bed_available_from(notice["vacating_date"])
            return (f"That room is full. {notice['tenant_name']} "
                    f"vacates on {notice['vacating_date']}, so the bed "
                    f"is available from "
                    f"{available_from.isoformat() if available_from else ''}. "
                    "Add the new tenant after that date.")
        return "That room is full. Choose a room with a free bed."

    @app.route("/tenants", methods=["GET", "POST"])
    @login_required
    def tenants():
        account = current_account()
        if request.method == "POST":
            room_id = int(request.form.get("room_id") or 0)
            name = request.form.get("name", "").strip()
            contact, error = parse_tenant_contact(request.form)
            documents, document_error = parse_document_uploads()
            missing_documents = (missing_required_documents(documents)
                                 if not document_error else [])
            if not name:
                flash("Please enter tenant name.")
            elif error:
                flash(error)
            elif document_error:
                flash(document_error)
            elif missing_documents:
                flash(documents_required_error(
                    "tenant_not_added_documents_required",
                    missing_documents))
            elif not room_has_space(room_id):
                flash(room_full_message(room_id))
            else:
                room = db().execute(
                    "SELECT * FROM rooms WHERE id = ? AND account_id = ?",
                    (room_id, account["id"])).fetchone()
                cursor = db().execute(
                    """INSERT INTO tenants
                       (account_id, room_id, name, phone, phone_on_whatsapp,
                        whatsapp_phone, email, rent, deposit, joining_date,
                        personal_due_day)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (account["id"], room_id, name, contact["phone"],
                     contact["phone_on_whatsapp"], contact["whatsapp_phone"],
                     contact["email"],
                     effective_rent(
                         int(request.form.get("rent") or 0),
                         room["default_rent"] if room else 0),
                     int(request.form.get("deposit") or 0),
                     request.form.get("joining_date") or today().isoformat(),
                     parse_personal_due_day(request.form)))
                save_tenant_documents(account, cursor.lastrowid, documents)
                db().commit()
                flash(f"{name} added.")
            return redirect(url_for("tenants"))
        month = selected_month()
        room_rows = db().execute(
            "SELECT * FROM rooms WHERE account_id = ? AND active = 1 ORDER BY name",
            (account["id"],)).fetchall()
        removed_rows = [dict(r) for r in db().execute(
            """SELECT t.*, r.name AS room_name,
                      r.default_rent AS room_default_rent FROM tenants t
               JOIN rooms r ON r.id = t.room_id
               WHERE t.account_id = ? AND t.active = 0
               ORDER BY t.name""", (account["id"],)).fetchall()]
        rows = enrich_rows_with_documents(
            account, tenant_rows(account, month))
        # "Add tenant to this room" from a room page preselects it.
        try:
            preselected_room_id = int(request.args.get("room_id") or 0)
        except ValueError:
            preselected_room_id = 0
        preselected_room = next(
            (r for r in room_rows if r["id"] == preselected_room_id), None)
        notices = {n["tenant_id"]: n for n in
                   vacate_notice_rows(account, status="active")}
        for row in rows:
            row["vacate_notice"] = notices.get(row["id"])
        return render_template(
            "tenants.html", rows=rows, rooms=room_rows,
            removed_rows=removed_rows,
            today=today().isoformat(),
            notice_setting_days=account["notice_period_days"] or 30,
            preselected_room=preselected_room,
            histories=payment_histories(account),
            month=month, month_label=month_label(month, current_language()))

    @app.route("/tenants/<int:tenant_id>/edit", methods=["POST"])
    @login_required
    def edit_tenant(tenant_id):
        """Correct a tenant added by mistake: name, room, rent, contact."""
        account = current_account()
        tenant = db().execute(
            """SELECT t.*, r.default_rent AS room_default_rent
               FROM tenants t JOIN rooms r ON r.id = t.room_id
               WHERE t.id = ? AND t.account_id = ?""",
            (tenant_id, account["id"])).fetchone()
        if tenant is None:
            flash("Tenant not found.")
            return redirect(url_for("tenants"))
        name = request.form.get("name", "").strip()
        room_id = int(request.form.get("room_id") or tenant["room_id"])
        room = db().execute(
            "SELECT * FROM rooms WHERE id = ? AND account_id = ?",
            (room_id, account["id"])).fetchone()
        contact, error = parse_tenant_contact(request.form)
        documents, document_error = parse_document_uploads()
        missing_documents = (
            missing_required_documents(
                documents, existing_document_types(account, tenant_id))
            if not document_error else [])
        if not name:
            flash("Tenant name cannot be empty.")
        elif error:
            flash(error)
        elif document_error:
            flash(document_error)
        elif missing_documents:
            flash(documents_required_error(
                "tenant_not_updated_documents_required",
                missing_documents))
        elif room is None:
            flash("Please choose a valid room.")
        elif tenant["active"] and not room_has_space(room_id, tenant_id):
            flash(room_full_message(room_id))
        else:
            db().execute(
                """UPDATE tenants SET name = ?, room_id = ?, phone = ?,
                   phone_on_whatsapp = ?, whatsapp_phone = ?, email = ?,
                   rent = ?, deposit = ?, joining_date = ?,
                   personal_due_day = ?
                   WHERE id = ? AND account_id = ?""",
                (name, room_id, contact["phone"],
                 contact["phone_on_whatsapp"], contact["whatsapp_phone"],
                 contact["email"],
                 effective_rent(int(request.form.get("rent") or 0),
                                room["default_rent"]),
                 int(request.form.get("deposit") or 0),
                 request.form.get("joining_date") or tenant["joining_date"],
                 parse_personal_due_day(request.form),
                 tenant_id, account["id"]))
            save_tenant_documents(account, tenant_id, documents)
            db().commit()
            flash(f"Tenant updated: {name} ({room['name']}).")
        return redirect(url_for("tenants"))

    # Older contact-only edit URL kept working; it now edits the tenant.
    @app.route("/tenants/<int:tenant_id>/contact", methods=["POST"])
    @login_required
    def update_tenant_contact(tenant_id):
        account = current_account()
        contact, error = parse_tenant_contact(request.form)
        if error:
            flash(error)
        else:
            db().execute(
                """UPDATE tenants SET phone = ?, phone_on_whatsapp = ?,
                   whatsapp_phone = ?, email = ?
                   WHERE id = ? AND account_id = ?""",
                (contact["phone"], contact["phone_on_whatsapp"],
                 contact["whatsapp_phone"], contact["email"],
                 tenant_id, account["id"]))
            db().commit()
            flash("Tenant contact updated.")
        return redirect(url_for("tenants"))

    @app.route("/tenants/<int:tenant_id>/vacate", methods=["POST"])
    @login_required
    def vacate_tenant(tenant_id):
        """Remove a tenant from the room. Payment history is kept, and the
        tenant can be added back from 'Removed / vacated tenants'."""
        account = current_account()
        tenant = db().execute(
            """SELECT t.name, r.name AS room_name FROM tenants t
               JOIN rooms r ON r.id = t.room_id
               WHERE t.id = ? AND t.account_id = ?""",
            (tenant_id, account["id"])).fetchone()
        if tenant is None:
            flash("Tenant not found.")
        else:
            db().execute(
                "UPDATE tenants SET active = 0 WHERE id = ? AND account_id = ?",
                (tenant_id, account["id"]))
            # Manual removal supersedes any active vacate notice.
            db().execute(
                """UPDATE vacate_notices SET status = 'cancelled'
                   WHERE tenant_id = ? AND account_id = ?
                     AND status = 'active'""",
                (tenant_id, account["id"]))
            db().commit()
            flash(f"Tenant removed: {tenant['name']} from {tenant['room_name']}. "
                  "Payment history is kept; you can add them back below.")
        return redirect(request.referrer or url_for("tenants"))

    @app.route("/tenants/<int:tenant_id>/restore", methods=["POST"])
    @login_required
    def restore_tenant(tenant_id):
        """Add a removed tenant back, if their room still has a free bed."""
        account = current_account()
        tenant = db().execute(
            """SELECT t.*, r.name AS room_name,
                      r.default_rent AS room_default_rent FROM tenants t
               JOIN rooms r ON r.id = t.room_id
               WHERE t.id = ? AND t.account_id = ?""",
            (tenant_id, account["id"])).fetchone()
        if tenant is None:
            flash("Tenant not found.")
        elif not room_has_space(tenant["room_id"], tenant_id):
            flash(f"Cannot add {tenant['name']} back: {tenant['room_name']} "
                  "is full now. Edit the tenant to choose another room first.")
        else:
            db().execute(
                "UPDATE tenants SET active = 1 WHERE id = ? AND account_id = ?",
                (tenant_id, account["id"]))
            db().commit()
            flash(f"Tenant added back: {tenant['name']} ({tenant['room_name']}).")
        return redirect(url_for("tenants"))

    # ---------- vacate notice ----------
    def parse_iso_date(value):
        try:
            return date.fromisoformat((value or "").strip())
        except ValueError:
            return None

    def tenant_pending_rent(account, tenant, upto):
        """Total unpaid rent from joining month to the vacating month.

        Each month counts rent minus payments for that month (never
        below zero per month), so the deposit refund calculation uses
        the tenant's full pending rent, not only this month's balance.
        """
        joining = parse_iso_date(tenant["joining_date"]) or upto
        month = joining.strftime("%Y-%m")
        last_month = upto.strftime("%Y-%m")
        if month > last_month:
            month = last_month
        paid_by_month = {
            row["month"]: row["total"]
            for row in db().execute(
                """SELECT month, COALESCE(SUM(amount), 0) AS total
                   FROM payments
                   WHERE account_id = ? AND tenant_id = ?
                   GROUP BY month""",
                (account["id"], tenant["id"])).fetchall()}
        pending = 0
        for _ in range(240):  # safety cap: 20 years of months
            pending += max(tenant["rent"] - paid_by_month.get(month, 0), 0)
            if month >= last_month:
                break
            month = shift_month(month, 1)
        return pending

    def auto_complete_due_vacates(account):
        """Auto-vacate tenants whose vacating date has passed.

        Rule: vacating on 20 Dec means the bed is occupied through
        20 Dec and empty from 21 Dec. So an active notice is only
        completed when today is AFTER the vacating date. The tenant
        moves to removed/vacated history, the bed counts vacant
        immediately, and the deposit refund snapshot stays pending
        until the owner marks it paid.
        """
        due = db().execute(
            """SELECT n.*, t.rent, t.deposit, t.joining_date
               FROM vacate_notices n
               JOIN tenants t ON t.id = n.tenant_id
               WHERE n.account_id = ? AND n.status = 'active'
                 AND t.active = 1 AND n.vacating_date < ?
               ORDER BY n.vacating_date, n.id""",
            (account["id"], today().isoformat())).fetchall()
        for notice in due:
            vacating = parse_iso_date(notice["vacating_date"])
            if vacating is None:
                continue
            tenant = {"id": notice["tenant_id"], "rent": notice["rent"],
                      "joining_date": notice["joining_date"]}
            pending = tenant_pending_rent(account, tenant, vacating)
            refund = deposit_refund(
                notice["deposit"], pending, notice["deductions"])
            available_from = bed_available_from(vacating)
            db().execute(
                """UPDATE vacate_notices
                   SET status = 'completed', completed_on = ?,
                       pending_rent = ?, refund_amount = ?
                   WHERE id = ? AND account_id = ?
                     AND status = 'active'""",
                (available_from.isoformat(), pending, refund,
                 notice["id"], account["id"]))
            db().execute(
                """UPDATE tenants SET active = 0
                   WHERE id = ? AND account_id = ?""",
                (notice["tenant_id"], account["id"]))
        if due:
            db().commit()
        return len(due)

    @app.before_request
    def auto_vacate_after_vacating_date():
        # Runs before dashboard/availability/room/tenant pages and
        # before adding a tenant, so a bed that became empty today
        # (day after vacating date) is free without manual action,
        # while a bed vacating today is still occupied/blocked.
        account = current_account()
        if account is not None:
            auto_complete_due_vacates(account)

    def vacate_notice_rows(account, status=None):
        """Vacate notices with notice days, pending rent and refund.

        Active notices show live pending rent / refund; completed
        notices show the snapshot taken when the vacate completed.
        Refund = deposit - pending rent - maintenance charge (can be
        negative: tenant still owes the owner).
        """
        query = """SELECT n.*, t.name AS tenant_name, t.phone,
                          t.phone_on_whatsapp, t.whatsapp_phone,
                          t.rent, t.deposit, t.joining_date,
                          t.active AS tenant_active,
                          r.name AS room_name
                   FROM vacate_notices n
                   JOIN tenants t ON t.id = n.tenant_id
                   JOIN rooms r ON r.id = t.room_id
                   WHERE n.account_id = ?"""
        params = [account["id"]]
        if status:
            query += " AND n.status = ?"
            params.append(status)
        query += " ORDER BY n.vacating_date, t.name"
        setting = account["notice_period_days"] or 30
        rows = []
        for notice in db().execute(query, params).fetchall():
            row = dict(notice)
            given = parse_iso_date(row["notice_given_date"])
            vacating = parse_iso_date(row["vacating_date"])
            row["notice_days"] = ((vacating - given).days
                                  if given and vacating else 0)
            row["days_left"] = ((vacating - today()).days
                                if vacating else 0)
            available_from = bed_available_from(vacating)
            row["bed_available_from"] = (
                available_from.isoformat() if available_from else "")
            row["short_notice"] = row["notice_days"] < setting
            row["notice_setting_days"] = setting
            if row["status"] == "completed":
                row["pending_rent"] = row["pending_rent"] or 0
                row["refund"] = (row["refund_amount"]
                                 if row["refund_amount"] is not None
                                 else deposit_refund(
                                     row["deposit"], row["pending_rent"],
                                     row["deductions"]))
            else:
                tenant = {"id": row["tenant_id"], "rent": row["rent"],
                          "joining_date": row["joining_date"]}
                row["pending_rent"] = tenant_pending_rent(
                    account, tenant, vacating or today())
                row["refund"] = deposit_refund(
                    row["deposit"], row["pending_rent"], row["deductions"])
            row["whatsapp_number"] = whatsapp_number_for(row)
            rows.append(row)
        return rows

    def owned_notice(account, notice_id):
        return next((n for n in vacate_notice_rows(account)
                     if n["id"] == notice_id), None)

    def parse_vacate_form(form):
        """Validate Add/Edit vacate notice. Returns (values, error)."""
        given = parse_iso_date(form.get("notice_given_date")) or today()
        vacating = parse_iso_date(form.get("vacating_date"))
        if vacating is None:
            return None, "Please enter the vacating date."
        if vacating < given:
            return None, ("Vacating date cannot be before the notice "
                          "given date.")
        try:
            deductions = max(int(form.get("deductions") or 0), 0)
        except ValueError:
            return None, "Maintenance charge must be a number (Rs)."
        return {
            "notice_given_date": given.isoformat(),
            "vacating_date": vacating.isoformat(),
            "notice_days": (vacating - given).days,
            "reason": form.get("reason", "").strip(),
            "deductions": deductions,
            "deduction_note": form.get("deduction_note", "").strip(),
        }, None

    def flash_notice_result(account, tenant_name, values):
        setting = account["notice_period_days"] or 30
        available_from = bed_available_from(values["vacating_date"])
        flash(f"Vacate notice saved for {tenant_name}: vacating on "
              f"{values['vacating_date']}, bed available from "
              f"{available_from.isoformat() if available_from else ''} "
              f"(notice period {values['notice_days']} days).")
        if values["notice_days"] < setting:
            flash(f"Warning: notice period is {values['notice_days']} "
                  f"days, less than your PG notice period setting of "
                  f"{setting} days.")

    @app.route("/vacates")
    @login_required
    def vacates():
        """Upcoming vacates + completed vacates with refund status."""
        account = current_account()
        return render_template(
            "vacates.html",
            upcoming=vacate_notice_rows(account, status="active"),
            completed=vacate_notice_rows(account, status="completed"),
            cancelled=vacate_notice_rows(account, status="cancelled"),
            today=today().isoformat())

    @app.route("/tenants/<int:tenant_id>/vacate-notice", methods=["POST"])
    @login_required
    def add_vacate_notice(tenant_id):
        account = current_account()
        tenant = db().execute(
            "SELECT * FROM tenants WHERE id = ? AND account_id = ?",
            (tenant_id, account["id"])).fetchone()
        values, error = parse_vacate_form(request.form)
        if tenant is None:
            flash("Tenant not found.")
        elif not tenant["active"]:
            flash(f"{tenant['name']} has already vacated / been removed.")
        elif error:
            flash(error)
        elif db().execute(
                """SELECT id FROM vacate_notices
                   WHERE account_id = ? AND tenant_id = ?
                     AND status = 'active'""",
                (account["id"], tenant_id)).fetchone():
            flash(f"{tenant['name']} already has an active vacate "
                  "notice. Edit or cancel that notice instead.")
        else:
            db().execute(
                """INSERT INTO vacate_notices
                   (account_id, tenant_id, notice_given_date,
                    vacating_date, reason, deductions, deduction_note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (account["id"], tenant_id, values["notice_given_date"],
                 values["vacating_date"], values["reason"],
                 values["deductions"], values["deduction_note"]))
            db().commit()
            flash_notice_result(account, tenant["name"], values)
        return redirect(request.referrer or url_for("vacates"))

    @app.route("/vacate-notices/<int:notice_id>/edit", methods=["POST"])
    @login_required
    def edit_vacate_notice(notice_id):
        account = current_account()
        notice = owned_notice(account, notice_id)
        values, error = parse_vacate_form(request.form)
        if notice is None:
            flash("Vacate notice not found.")
        elif notice["status"] != "active":
            flash("Only an active vacate notice can be edited.")
        elif error:
            flash(error)
        else:
            db().execute(
                """UPDATE vacate_notices
                   SET notice_given_date = ?, vacating_date = ?,
                       reason = ?, deductions = ?, deduction_note = ?
                   WHERE id = ? AND account_id = ?""",
                (values["notice_given_date"], values["vacating_date"],
                 values["reason"], values["deductions"],
                 values["deduction_note"], notice_id, account["id"]))
            db().commit()
            flash_notice_result(account, notice["tenant_name"], values)
        return redirect(request.referrer or url_for("vacates"))

    @app.route("/vacate-notices/<int:notice_id>/cancel", methods=["POST"])
    @login_required
    def cancel_vacate_notice(notice_id):
        account = current_account()
        notice = owned_notice(account, notice_id)
        if notice is None:
            flash("Vacate notice not found.")
        elif notice["status"] != "active":
            flash("Only an active vacate notice can be cancelled.")
        else:
            db().execute(
                """UPDATE vacate_notices SET status = 'cancelled'
                   WHERE id = ? AND account_id = ?""",
                (notice_id, account["id"]))
            db().commit()
            flash(f"Vacate notice cancelled for "
                  f"{notice['tenant_name']}. They stay in "
                  f"{notice['room_name']}.")
        return redirect(request.referrer or url_for("vacates"))

    @app.route("/vacate-notices/<int:notice_id>/complete",
               methods=["POST"])
    @login_required
    def complete_vacate(notice_id):
        """Complete vacate only AFTER the vacating date.

        Vacating on 20 Dec means the bed is occupied through 20 Dec
        and empty from 21 Dec. Normally auto-complete has already
        run on 21 Dec; this route remains as a safe fallback.
        """
        account = current_account()
        notice = owned_notice(account, notice_id)
        if notice is None:
            flash("Vacate notice not found.")
            return redirect(url_for("vacates"))
        if notice["status"] != "active":
            flash("This vacate notice is not active.")
            return redirect(request.referrer or url_for("vacates"))
        vacating = parse_iso_date(notice["vacating_date"])
        if vacating and today() <= vacating:
            flash(f"Cannot complete vacate on or before the vacating "
                  f"date {notice['vacating_date']}. "
                  f"{notice['tenant_name']} occupies the bed through "
                  f"{notice['vacating_date']}; bed available from "
                  f"{notice['bed_available_from']}.")
            return redirect(request.referrer or url_for("vacates"))
        try:
            deductions = max(int(request.form.get("deductions")
                                 if request.form.get("deductions") not in
                                 (None, "") else notice["deductions"]), 0)
        except ValueError:
            flash("Maintenance charge must be a number (Rs).")
            return redirect(request.referrer or url_for("vacates"))
        deduction_note = request.form.get(
            "deduction_note", notice["deduction_note"] or "").strip()
        pending = notice["pending_rent"]
        refund = deposit_refund(notice["deposit"], pending, deductions)
        db().execute(
            """UPDATE vacate_notices
               SET status = 'completed', completed_on = ?,
                   deductions = ?, deduction_note = ?,
                   pending_rent = ?, refund_amount = ?
               WHERE id = ? AND account_id = ?""",
            (notice["bed_available_from"], deductions, deduction_note,
             pending, refund, notice_id, account["id"]))
        db().execute(
            "UPDATE tenants SET active = 0 WHERE id = ? AND account_id = ?",
            (notice["tenant_id"], account["id"]))
        db().commit()
        if refund > 0:
            flash(f"Vacate completed: {notice['tenant_name']} left "
                  f"{notice['room_name']}, bed is free now. Deposit "
                  f"refund to tenant: Rs {refund:,} "
                  f"(deposit Rs {notice['deposit']:,} - pending rent "
                  f"Rs {pending:,} - maintenance charge Rs {deductions:,}).")
        elif refund < 0:
            flash(f"Vacate completed: {notice['tenant_name']} left "
                  f"{notice['room_name']}, bed is free now. No refund: "
                  f"tenant still owes Rs {abs(refund):,} after deposit "
                  f"adjustment.")
        else:
            flash(f"Vacate completed: {notice['tenant_name']} left "
                  f"{notice['room_name']}, bed is free now. Deposit "
                  f"fully adjusted, refund Rs 0.")
        return redirect(url_for("vacates"))

    @app.route("/vacate-notices/<int:notice_id>/refund-paid",
               methods=["POST"])
    @login_required
    def mark_refund_paid(notice_id):
        account = current_account()
        notice = owned_notice(account, notice_id)
        if notice is None:
            flash("Vacate notice not found.")
        elif notice["status"] != "completed":
            flash("Complete the vacate first, then mark refund paid.")
        elif notice["refund"] <= 0:
            flash("No deposit refund to pay for this tenant.")
        elif notice["refund_paid"]:
            flash("Refund is already marked paid.")
        else:
            paid_on = (parse_iso_date(request.form.get("refund_paid_on"))
                       or today())
            method = request.form.get("refund_method", "UPI").strip() or "UPI"
            db().execute(
                """UPDATE vacate_notices
                   SET refund_paid = 1, refund_paid_on = ?,
                       refund_method = ?
                   WHERE id = ? AND account_id = ?""",
                (paid_on.isoformat(), method, notice_id, account["id"]))
            db().commit()
            flash(f"Deposit refund Rs {notice['refund']:,} paid to "
                  f"{notice['tenant_name']} on {paid_on.isoformat()} "
                  f"by {method}.")
        return redirect(request.referrer or url_for("vacates"))

    @app.route("/vacate-notices/<int:notice_id>/whatsapp",
               methods=["POST"])
    @login_required
    def send_vacate_whatsapp(notice_id):
        """WhatsApp confirmation: vacate date + deposit refund amount.
        WhatsApp only, SMS/call/copy fallback if no WhatsApp number."""
        account = current_account()
        notice = owned_notice(account, notice_id)
        if notice is None:
            flash("Vacate notice not found.")
            return redirect(url_for("vacates"))
        lang = current_language()
        message = vacate_message(
            account["pg_name"], notice["vacating_date"],
            notice["deposit"], notice["pending_rent"],
            notice["deductions"], notice["refund"], lang=lang)
        result = {
            "name": notice["tenant_name"],
            "room_name": notice["room_name"],
            "vacating_date": notice["vacating_date"],
            "refund": notice["refund"], "message": message,
            "checklist": manual_whatsapp_or_fallback(notice, message,
                                                  lang=lang),
            "call": tel_link(notice.get("phone")),
        }
        return render_template("vacate_send.html", result=result)

    # ---------- staff ----------
    STAFF_ROLES = ("cook", "helper", "cleaner", "warden", "security",
                   "other")

    def parse_staff_form(form):
        """Validate Add/Edit staff. Returns (values, error).

        Phone is required and must be exactly 10 digits (a pasted +91
        is removed); the Same WhatsApp tick hides the separate
        WhatsApp field exactly like the tenant form.
        """
        name = form.get("name", "").strip()
        role = form.get("role", "other").strip().lower()
        if role not in STAFF_ROLES:
            role = "other"
        contact, error = parse_tenant_contact(form)
        if not name:
            return None, "Please enter staff name."
        if error:
            return None, error
        if not contact["phone"]:
            return None, ("Staff phone number must be exactly 10 digits "
                          "starting with 6, 7, 8 or 9.")
        try:
            salary = int(form.get("monthly_salary") or 0)
        except ValueError:
            return None, "Monthly salary must be a number."
        if salary < 0:
            return None, "Monthly salary cannot be negative."
        return {"name": name, "role": role, "phone": contact["phone"],
                "phone_on_whatsapp": contact["phone_on_whatsapp"],
                "whatsapp_phone": contact["whatsapp_phone"],
                "monthly_salary": salary,
                "joining_date": form.get("joining_date")
                or today().isoformat()}, None

    def valid_month(value):
        try:
            return datetime.strptime(value or "", "%Y-%m").strftime("%Y-%m")
        except ValueError:
            return current_month()

    def staff_member(account, staff_id):
        return db().execute(
            "SELECT * FROM staff WHERE id = ? AND account_id = ?",
            (staff_id, account["id"])).fetchone()

    def salary_settlement(account, staff_id, month):
        row = db().execute(
            """SELECT * FROM staff_salary_settlements
               WHERE account_id = ? AND staff_id = ? AND month = ?""",
            (account["id"], staff_id, month)).fetchone()
        return dict(row) if row else None

    def staff_advances_total(account, staff_id, month, exclude_id=None):
        query = """SELECT COALESCE(SUM(amount), 0) AS total
                   FROM staff_advances
                   WHERE account_id = ? AND staff_id = ? AND month = ?"""
        params = [account["id"], staff_id, month]
        if exclude_id:
            query += " AND id != ?"
            params.append(exclude_id)
        return db().execute(query, params).fetchone()["total"]

    def staff_rows(account, month):
        """Staff with this month's advances and remaining salary.

        Remaining salary to pay = monthly salary - advances taken
        that month (example: salary Rs 15,000, took Rs 1,000 today,
        remaining Rs 14,000). A new month has no advances, so the
        remaining amount resets automatically. Once the owner marks
        the remaining salary paid, the month is settled and the
        remaining amount becomes Rs 0.
        """
        rows = [dict(r) for r in db().execute(
            """SELECT * FROM staff WHERE account_id = ?
               ORDER BY name""", (account["id"],)).fetchall()]
        for row in rows:
            row["whatsapp_number"] = whatsapp_number_for(row)
            row["advances"] = [dict(a) for a in db().execute(
                """SELECT * FROM staff_advances
                   WHERE account_id = ? AND staff_id = ? AND month = ?
                   ORDER BY taken_on, id""",
                (account["id"], row["id"], month)).fetchall()]
            row["total_taken"] = sum(a["amount"] for a in row["advances"])
            row["settlement"] = salary_settlement(account, row["id"], month)
            # A settled month keeps the salary snapshot from settlement
            # day, even if the monthly salary is edited later.
            row["salary_for_month"] = (
                row["settlement"]["salary_amount"] if row["settlement"]
                else row["monthly_salary"])
            remaining = row["salary_for_month"] - row["total_taken"]
            row["extra_taken"] = max(-remaining, 0)
            row["remaining_to_pay"] = (
                0 if row["settlement"] else max(remaining, 0))
        return rows

    def parse_advance_form(form):
        """Validate Staff took money / Add advance. Returns (values, error)."""
        try:
            amount = int(form.get("amount") or 0)
        except ValueError:
            return None, "Advance amount must be a number."
        if amount <= 0:
            return None, "Advance amount must be more than Rs 0."
        taken_on = form.get("taken_on") or today().isoformat()
        try:
            taken_on = datetime.strptime(
                taken_on, "%Y-%m-%d").date().isoformat()
        except ValueError:
            return None, "Please choose a valid date taken."
        return {"amount": amount, "taken_on": taken_on,
                "month": taken_on[:7],
                "note": form.get("note", "").strip()}, None

    def flash_advance_result(member, month, action):
        total = staff_advances_total(
            current_account(), member["id"], month)
        remaining = max(member["monthly_salary"] - total, 0)
        flash(f"{action}: {member['name']} took money. "
              f"Total taken this month Rs {total:,}. "
              f"Remaining salary to pay Rs {remaining:,}.")
        if total > member["monthly_salary"]:
            flash(f"Warning: {member['name']} has taken Rs {total:,} "
                  f"advance, more than the monthly salary "
                  f"Rs {member['monthly_salary']:,}. Extra taken beyond "
                  f"salary: Rs {total - member['monthly_salary']:,}. "
                  "Remaining salary to pay is Rs 0.")

    @app.route("/staff", methods=["GET", "POST"])
    @login_required
    def staff():
        account = current_account()
        month = valid_month(request.args.get("month")
                            or request.form.get("month"))
        if request.method == "POST":
            values, error = parse_staff_form(request.form)
            if error:
                flash(error)
            else:
                db().execute(
                    """INSERT INTO staff
                       (account_id, name, role, phone, phone_on_whatsapp,
                        whatsapp_phone, monthly_salary, joining_date)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (account["id"], values["name"], values["role"],
                     values["phone"], values["phone_on_whatsapp"],
                     values["whatsapp_phone"], values["monthly_salary"],
                     values["joining_date"]))
                db().commit()
                flash(f"Staff added: {values['name']}.")
            return redirect(url_for("staff", month=month))
        rows = staff_rows(account, month)
        default_advance_date = (
            today().isoformat() if month == current_month()
            else month + "-01")
        return render_template(
            "staff.html", staff=rows, roles=STAFF_ROLES,
            staff_count=len(rows), month=month,
            month_label=month_label(month, current_language()),
            prev_month=shift_month(month, -1),
            next_month=shift_month(month, 1),
            default_advance_date=default_advance_date,
            salary_total=sum(r["salary_for_month"] for r in rows),
            taken_total=sum(r["total_taken"] for r in rows),
            remaining_total=sum(r["remaining_to_pay"] for r in rows))

    @app.route("/staff/<int:staff_id>/edit", methods=["POST"])
    @login_required
    def edit_staff(staff_id):
        account = current_account()
        month = valid_month(request.form.get("month"))
        member = staff_member(account, staff_id)
        if member is None:
            flash("Staff member not found.")
            return redirect(url_for("staff", month=month))
        values, error = parse_staff_form(request.form)
        if error:
            flash(error)
        else:
            db().execute(
                """UPDATE staff SET name = ?, role = ?, phone = ?,
                   phone_on_whatsapp = ?, whatsapp_phone = ?,
                   monthly_salary = ?, joining_date = ?
                   WHERE id = ? AND account_id = ?""",
                (values["name"], values["role"], values["phone"],
                 values["phone_on_whatsapp"], values["whatsapp_phone"],
                 values["monthly_salary"], values["joining_date"],
                 staff_id, account["id"]))
            db().commit()
            flash(f"Staff updated: {values['name']}.")
        return redirect(url_for("staff", month=month))

    @app.route("/staff/<int:staff_id>/delete", methods=["POST"])
    @login_required
    def delete_staff(staff_id):
        account = current_account()
        month = valid_month(request.form.get("month"))
        member = staff_member(account, staff_id)
        if member is None:
            flash("Staff member not found.")
        else:
            for table in ("staff_advances", "staff_salary_settlements"):
                db().execute(
                    f"DELETE FROM {table} "
                    "WHERE staff_id = ? AND account_id = ?",
                    (staff_id, account["id"]))
            db().execute(
                "DELETE FROM staff WHERE id = ? AND account_id = ?",
                (staff_id, account["id"]))
            db().commit()
            flash(f"Staff removed: {member['name']}.")
        return redirect(url_for("staff", month=month))

    @app.route("/staff/<int:staff_id>/advances", methods=["POST"])
    @login_required
    def add_staff_advance(staff_id):
        account = current_account()
        member = staff_member(account, staff_id)
        if member is None:
            flash("Staff member not found.")
            return redirect(url_for("staff"))
        values, error = parse_advance_form(request.form)
        if error:
            flash(error)
            return redirect(url_for(
                "staff", month=valid_month(request.form.get("month"))))
        if salary_settlement(account, staff_id, values["month"]):
            flash(f"{member['name']}'s salary is already settled for "
                  f"{month_label(values['month'], current_language())}. "
                  "Undo the salary settlement first to add an advance.")
            return redirect(url_for("staff", month=values["month"]))
        db().execute(
            """INSERT INTO staff_advances
               (account_id, staff_id, month, amount, taken_on, note)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (account["id"], staff_id, values["month"], values["amount"],
             values["taken_on"], values["note"]))
        db().commit()
        flash_advance_result(member, values["month"], "Advance added")
        return redirect(url_for("staff", month=values["month"]))

    def staff_advance(account, staff_id, advance_id):
        return db().execute(
            """SELECT * FROM staff_advances
               WHERE id = ? AND staff_id = ? AND account_id = ?""",
            (advance_id, staff_id, account["id"])).fetchone()

    @app.route("/staff/<int:staff_id>/advances/<int:advance_id>/edit",
               methods=["POST"])
    @login_required
    def edit_staff_advance(staff_id, advance_id):
        account = current_account()
        member = staff_member(account, staff_id)
        advance = staff_advance(account, staff_id, advance_id)
        if member is None or advance is None:
            flash("Staff advance not found.")
            return redirect(url_for("staff"))
        values, error = parse_advance_form(request.form)
        if error:
            flash(error)
            return redirect(url_for("staff", month=advance["month"]))
        for settled_month in {advance["month"], values["month"]}:
            if salary_settlement(account, staff_id, settled_month):
                flash(f"{member['name']}'s salary is already settled for "
                      f"{month_label(settled_month, current_language())}. "
                      "Undo the salary settlement first to edit an advance.")
                return redirect(url_for("staff", month=advance["month"]))
        db().execute(
            """UPDATE staff_advances
               SET month = ?, amount = ?, taken_on = ?, note = ?
               WHERE id = ? AND staff_id = ? AND account_id = ?""",
            (values["month"], values["amount"], values["taken_on"],
             values["note"], advance_id, staff_id, account["id"]))
        db().commit()
        flash_advance_result(member, values["month"], "Advance updated")
        return redirect(url_for("staff", month=values["month"]))

    @app.route("/staff/<int:staff_id>/advances/<int:advance_id>/delete",
               methods=["POST"])
    @login_required
    def delete_staff_advance(staff_id, advance_id):
        account = current_account()
        member = staff_member(account, staff_id)
        advance = staff_advance(account, staff_id, advance_id)
        if member is None or advance is None:
            flash("Staff advance not found.")
            return redirect(url_for("staff"))
        if salary_settlement(account, staff_id, advance["month"]):
            flash(f"{member['name']}'s salary is already settled for "
                  f"{month_label(advance['month'], current_language())}. "
                  "Undo the salary settlement first to remove an advance.")
            return redirect(url_for("staff", month=advance["month"]))
        db().execute(
            """DELETE FROM staff_advances
               WHERE id = ? AND staff_id = ? AND account_id = ?""",
            (advance_id, staff_id, account["id"]))
        db().commit()
        total = staff_advances_total(account, staff_id, advance["month"])
        remaining = max(member["monthly_salary"] - total, 0)
        flash(f"Advance removed for {member['name']}. Total taken this "
              f"month Rs {total:,}. Remaining salary to pay "
              f"Rs {remaining:,}.")
        return redirect(url_for("staff", month=advance["month"]))

    @app.route("/staff/<int:staff_id>/salary/settle", methods=["POST"])
    @login_required
    def settle_staff_salary(staff_id):
        account = current_account()
        month = valid_month(request.form.get("month"))
        member = staff_member(account, staff_id)
        if member is None:
            flash("Staff member not found.")
            return redirect(url_for("staff", month=month))
        if salary_settlement(account, staff_id, month):
            flash(f"{member['name']}'s salary is already settled for "
                  f"{month_label(month, current_language())}.")
            return redirect(url_for("staff", month=month))
        total_taken = staff_advances_total(account, staff_id, month)
        remaining_paid = max(member["monthly_salary"] - total_taken, 0)
        db().execute(
            """INSERT INTO staff_salary_settlements
               (account_id, staff_id, month, salary_amount,
                advances_total, remaining_paid, settled_on)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (account["id"], staff_id, month, member["monthly_salary"],
             total_taken, remaining_paid, today().isoformat()))
        db().commit()
        flash(f"Salary settled for {member['name']} for "
              f"{month_label(month, current_language())}: salary "
              f"Rs {member['monthly_salary']:,}, advance taken "
              f"Rs {total_taken:,}, remaining salary paid "
              f"Rs {remaining_paid:,}.")
        return redirect(url_for("staff", month=month))

    @app.route("/staff/<int:staff_id>/salary/undo-settlement",
               methods=["POST"])
    @login_required
    def undo_staff_salary_settlement(staff_id):
        account = current_account()
        month = valid_month(request.form.get("month"))
        member = staff_member(account, staff_id)
        if member is None:
            flash("Staff member not found.")
            return redirect(url_for("staff", month=month))
        db().execute(
            """DELETE FROM staff_salary_settlements
               WHERE account_id = ? AND staff_id = ? AND month = ?""",
            (account["id"], staff_id, month))
        db().commit()
        flash(f"Salary settlement undone for {member['name']} for "
              f"{month_label(month, current_language())}.")
        return redirect(url_for("staff", month=month))

    # ---------- payments ----------
    @app.route("/pay", methods=["POST"])
    @login_required
    def pay():
        account = current_account()
        tenant_id = int(request.form.get("tenant_id") or 0)
        month = request.form.get("month") or current_month()
        tenant = db().execute(
            """SELECT t.*, r.default_rent AS room_default_rent
               FROM tenants t JOIN rooms r ON r.id = t.room_id
               WHERE t.id = ? AND t.account_id = ?""",
            (tenant_id, account["id"])).fetchone()
        if tenant is None:
            flash("Tenant not found.")
            return redirect(url_for("dashboard", month=month))
        already_paid = db().execute(
            """SELECT COALESCE(SUM(amount), 0) AS total FROM payments
               WHERE tenant_id = ? AND month = ?""",
            (tenant_id, month)).fetchone()["total"]
        balance = (effective_rent(tenant["rent"],
                                  tenant["room_default_rent"])
                   - already_paid)
        amount = request.form.get("amount", "").strip()
        amount = int(amount) if amount else balance  # blank = pay full balance
        if amount <= 0 or balance <= 0:
            flash("Nothing pending for this tenant.")
        else:
            # Claim the next receipt number for this account/PG
            # (001, 002, 003, ...). The counter only moves forward and
            # is committed with the payment, so removing/undoing a
            # payment never makes its number available again.
            db().execute(
                """UPDATE accounts
                   SET next_receipt_number =
                       COALESCE(next_receipt_number, 1) + 1
                   WHERE id = ?""", (account["id"],))
            receipt_number = db().execute(
                """SELECT next_receipt_number - 1 AS claimed
                   FROM accounts WHERE id = ?""",
                (account["id"],)).fetchone()["claimed"]
            paid_on = (parse_iso_date(request.form.get("paid_on"))
                       or today())
            method = request.form.get("method", "UPI").strip() or "UPI"
            if method not in ("Cash", "UPI", "Bank transfer", "Card",
                              "Other"):
                method = "Other"
            cursor = db().execute(
                """INSERT INTO payments
                   (account_id, tenant_id, month, amount, method, reference,
                    paid_on, receipt_number)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (account["id"], tenant_id, month, min(amount, balance),
                 method, request.form.get("reference", "").strip(),
                 paid_on.isoformat(), receipt_number))
            payment_id = cursor.lastrowid
            db().commit()
            # Free automatic email receipt only when SMTP is configured
            # and tenant email exists. WhatsApp stays manual below.
            attempt_receipt_email(account, payment_id)
            if account["sms_auto_receipt"]:
                attempt_receipt_sms(account, payment_id)
            flash(f"Payment recorded for {tenant['name']}. "
                  "Receipt is ready now.")
            return redirect(url_for("receipt_send", payment_id=payment_id))
        return redirect(request.referrer or url_for("dashboard", month=month))

    @app.route("/payments")
    @login_required
    def payments():
        account = current_account()
        month = canonical_month(selected_month())
        history = month_payments(account, month)
        return render_template(
            "payments.html", payments=history, month=month,
            month_label=month_label(month, current_language()),
            previous_month=shift_month(month, -1),
            next_month=shift_month(month, 1))

    @app.route("/payments/<int:payment_id>/undo", methods=["POST"])
    @login_required
    def undo_payment(payment_id):
        """Remove a payment entry recorded by mistake (undo mark paid)."""
        account = current_account()
        payment = db().execute(
            """SELECT p.amount, p.month, t.name AS tenant_name
               FROM payments p JOIN tenants t ON t.id = p.tenant_id
               WHERE p.id = ? AND p.account_id = ?""",
            (payment_id, account["id"])).fetchone()
        if payment is None:
            flash("Payment not found.")
        else:
            db().execute("DELETE FROM payments WHERE id = ? AND account_id = ?",
                         (payment_id, account["id"]))
            db().commit()
            flash(f"Payment removed: Rs {payment['amount']:,} from "
                  f"{payment['tenant_name']} for {month_label(payment['month'], current_language())}. "
                  "That rent is pending again.")
        return redirect(request.referrer or url_for("payments"))

    def receipt_details(account, payment_id):
        payment = db().execute(
            """SELECT p.*, t.name AS tenant_name, t.phone, t.phone_on_whatsapp,
                      t.whatsapp_phone, t.email, t.rent,
                      r.default_rent AS room_default_rent,
                      r.name AS room_name
               FROM payments p
               JOIN tenants t ON t.id = p.tenant_id
               JOIN rooms r ON r.id = t.room_id
               WHERE p.id = ? AND p.account_id = ?""",
            (payment_id, account["id"])).fetchone()
        if payment is None:
            return None, None
        paid_total = db().execute(
            """SELECT COALESCE(SUM(amount), 0) AS total FROM payments
               WHERE tenant_id = ? AND month = ?""",
            (payment["tenant_id"], payment["month"])).fetchone()["total"]
        balance = max(effective_rent(payment["rent"],
                                     payment["room_default_rent"])
                      - paid_total, 0)
        receipt_no = format_receipt_number(payment["receipt_number"])
        text = receipt_message(
            account["pg_name"], account["owner_name"], payment["tenant_name"],
            payment["room_name"], payment["month"], payment["amount"], balance,
            payment["paid_on"], payment["method"], payment["reference"],
            receipt_no, lang=current_language())
        payment = dict(payment)
        payment["balance"] = balance
        payment["receipt_no"] = receipt_no
        # Text receipt: one button opens this tenant's WhatsApp chat
        # (wa.me/<tenant number>) with the receipt text ready to send.
        payment["whatsapp_url"] = whatsapp_link(
            whatsapp_number_for(payment), text)
        return payment, text

    def attempt_receipt_email(account, payment_id):
        """Auto-email receipt via SMTP if configured; store honest status."""
        payment, text = receipt_details(account, payment_id)
        if payment is None:
            return {"status": "missing", "detail": "Receipt not found."}
        subject = (f"{account['pg_name']} - Rent Receipt "
                   f"{payment['receipt_no']} - "
                   f"{month_label(payment['month'], 'en')}")
        result = email_checklist(
            payment, subject, text, lang=current_language())
        sent_at = (datetime.now().isoformat(timespec="seconds")
                   if result["status"] == "sent" else "")
        db().execute(
            """UPDATE payments SET email_status = ?, email_sent_at = ?,
               email_note = ? WHERE id = ? AND account_id = ?""",
            (result["status"], sent_at, result["detail"],
             payment_id, account["id"]))
        db().commit()
        return result

    def attempt_receipt_sms(account, payment_id):
        """Auto-SMS receipt if owner turned it on; store honest status."""
        payment, text = receipt_details(account, payment_id)
        if payment is None:
            return {"status": "missing", "detail": "Receipt not found."}
        variables = [account["pg_name"], payment["receipt_no"],
                     f"{payment['amount']:,}", f"{payment['balance']:,}",
                     month_label(payment["month"], "en")]
        try:
            detail = send_sms(
                account_sms_settings(account, "receipt"),
                payment.get("phone"), text, variables,
                transport=sms_transport())
            status = "sent"
        except Exception as error:
            detail, status = f"SMS not sent. {error}", "failed"
        sent_at = (datetime.now().isoformat(timespec="seconds")
                   if status == "sent" else "")
        db().execute(
            """UPDATE payments SET sms_status = ?, sms_sent_at = ?,
               sms_note = ? WHERE id = ? AND account_id = ?""",
            (status, sent_at, detail, payment_id, account["id"]))
        db().commit()
        return {"status": status, "detail": detail}


    # ---------- receipt / report downloads ----------
    def canonical_month(value):
        year, month_number = parse_month(value)
        return f"{year:04d}-{month_number:02d}"

    def month_payments(account, month):
        """This account's payments for one month, receipt-number order."""
        payments = []
        for payment in db().execute(
            """SELECT p.*, t.name AS tenant_name, t.rent, t.phone,
                      t.phone_on_whatsapp, t.whatsapp_phone,
                      r.name AS room_name,
                      MAX(COALESCE(NULLIF(t.rent, 0), r.default_rent)
                          - (SELECT COALESCE(SUM(p2.amount), 0)
                                     FROM payments p2
                                     WHERE p2.tenant_id = p.tenant_id
                                       AND p2.month = p.month), 0) AS balance
               FROM payments p
               JOIN tenants t ON t.id = p.tenant_id
               JOIN rooms r ON r.id = t.room_id
               WHERE p.account_id = ? AND p.month = ?
               ORDER BY COALESCE(p.receipt_number, 999999), p.paid_on, p.id""",
                (account["id"], month)):
            payment = dict(payment)
            payment["pdf_filename"] = receipt_pdf_filename(
                format_receipt_number(payment["receipt_number"]),
                payment["tenant_name"], payment["room_name"])
            details, _text = receipt_details(account, payment["id"])
            payment["whatsapp_url"] = (
                details["whatsapp_url"] if details else "")
            payments.append(payment)
        return payments

    def download_response(data, filename, mimetype):
        """Direct attachment download (phone/computer saves the file)."""
        response = send_file(
            io.BytesIO(data), mimetype=mimetype, as_attachment=True,
            download_name=filename, max_age=0)
        response.headers["Content-Length"] = str(len(data))
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def payments_summary_csv(account, month, payments):
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(["Receipt number", "Tenant", "Room", "Month",
                         "Amount paid", "Balance pending",
                         "Paid on", "Method", "Reference"])
        total = 0
        for payment in payments:
            _details, _text = receipt_details(account, payment["id"])
            balance = _details["balance"] if _details else 0
            total += payment["amount"]
            writer.writerow([
                format_receipt_number(payment["receipt_number"]),
                payment["tenant_name"], payment["room_name"],
                month_label(month, "en"), f"Rs {payment['amount']:,}",
                f"Rs {balance:,}",
                payment["paid_on"], payment["method"],
                payment["reference"] or ""])
        writer.writerow(["", "", "", "Total amount paid",
                         f"Rs {total:,}", "", "", "", ""])
        # utf-8-sig so Excel/phone spreadsheet apps open names correctly.
        return output.getvalue().encode("utf-8-sig")

    def receipt_pdf(account, payment_id):
        payment, text = receipt_details(account, payment_id)
        if payment is None:
            return None, None
        title = (f"Receipt {payment['receipt_no']} - "
                 f"{payment['tenant_name']}")
        amount_lines = [
            f"Amount paid: Rs {payment['amount']:,}",
            f"Balance pending: Rs {payment['balance']:,}",
            "",
        ]
        return payment, make_text_pdf(
            title, amount_lines + text.splitlines())

    @app.route("/payments/<int:payment_id>/receipt.pdf")
    @login_required
    def receipt_pdf_download(payment_id):
        account = current_account()
        payment, pdf = receipt_pdf(account, payment_id)
        if payment is None:
            return "Receipt not found", 404
        filename = receipt_pdf_filename(
            payment["receipt_no"], payment["tenant_name"],
            payment["room_name"])
        return download_response(pdf, filename, "application/pdf")

    @app.route("/payments/receipts.zip")
    @app.route("/reports/receipts.zip")
    @login_required
    def receipts_zip():
        """One click: every receipt of the selected month in one ZIP.

        Example: "December 2026 Receipts.zip" containing a folder
        "December 2026 Receipts/" with
        "Receipt_001_-_Tenant_-_101.pdf" files plus the payments
        summary CSV.
        """
        account = current_account()
        month = canonical_month(selected_month())
        folder = f"{month_label(month, 'en')} Receipts"
        payments = month_payments(account, month)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(f"{folder}/", "")
            for payment in payments:
                details, pdf = receipt_pdf(account, payment["id"])
                filename = receipt_pdf_filename(
                    details["receipt_no"], details["tenant_name"],
                    details["room_name"])
                archive.writestr(f"{folder}/{filename}", pdf)
            archive.writestr(
                f"{folder}/Payments summary.csv",
                payments_summary_csv(account, month, payments))
            if not payments:
                archive.writestr(
                    f"{folder}/No receipts this month.txt",
                    f"No receipts were recorded for "
                    f"{month_label(month, 'en')}.\n")
        return download_response(
            buffer.getvalue(), f"{folder}.zip", "application/zip")

    @app.route("/payments/export.csv")
    @app.route("/reports/payments.csv")
    @login_required
    def payments_csv():
        account = current_account()
        month = canonical_month(selected_month())
        data = payments_summary_csv(
            account, month, month_payments(account, month))
        filename = f"{month_label(month, 'en')} Payments.csv"
        return download_response(data, filename, "text/csv; charset=utf-8")

    @app.route("/receipt/<int:payment_id>")
    @login_required
    def receipt(payment_id):
        account = current_account()
        payment, text = receipt_details(account, payment_id)
        if payment is None:
            return "Receipt not found", 404
        return Response(text, mimetype="text/plain")

    @app.route("/payments/<int:payment_id>/receipt-send")
    @login_required
    def receipt_send(payment_id):
        """Receipt panel: one Send receipt on WhatsApp button.

        Tap opens that tenant's WhatsApp chat directly
        (wa.me/<tenant number>) with the receipt text ready; the
        owner presses Send in WhatsApp. No PDF share flow. Email may
        already have auto-sent via SMTP; only a sent status line is
        shown.
        """
        account = current_account()
        payment, text = receipt_details(account, payment_id)
        if payment is None:
            flash("Receipt not found.")
            return redirect(url_for("payments"))
        return render_template(
            "receipt.html", payment=payment, receipt_text=text,
            sms_status=sms_status(dict(account)),
            month_label=month_label(payment["month"], current_language()))

    @app.route("/payments/<int:payment_id>/receipt-email-send",
               methods=["POST"])
    @login_required
    def receipt_email_send(payment_id):
        """Send/resend receipt email via configured SMTP server."""
        account = current_account()
        payment, _text = receipt_details(account, payment_id)
        if payment is None:
            flash("Receipt not found.")
            return redirect(url_for("payments"))
        result = attempt_receipt_email(account, payment_id)
        flash(result["detail"])
        return redirect(url_for("receipt_send", payment_id=payment_id))

    @app.route("/payments/<int:payment_id>/receipt-sms-send",
               methods=["POST"])
    @login_required
    def receipt_sms_send(payment_id):
        """Send/resend receipt by automatic SMS (paid option)."""
        account = current_account()
        payment, _text = receipt_details(account, payment_id)
        if payment is None:
            flash("Receipt not found.")
            return redirect(url_for("payments"))
        result = attempt_receipt_sms(account, payment_id)
        flash(result["detail"])
        return redirect(url_for("receipt_send", payment_id=payment_id))

    # ---------- Search Everything ----------
    # One global search for the signed-in account only. Every query
    # below is filtered by account_id, so another PG's tenants,
    # payments or documents can never appear. The search page works
    # without JavaScript (GET /search?q=...) and live as the owner
    # types (GET /search.json?q=... from static/app.js).
    SEARCH_GROUP_LIMIT = 20
    SEARCH_LANGUAGES = tuple(LANGUAGES)

    def search_text(value):
        return " ".join(str(value or "").casefold().split())

    def search_matches(query, values):
        """All query words must match somewhere in the values.

        Matching is forgiving for phone use: case is ignored, a
        partial phone number matches, +91/spaces are ignored for
        digit searches, amounts match with or without commas/Rs,
        and receipt 001 / #001 / receipt 1 all find receipt 001.
        """
        # Match each field separately: joining every field first
        # would let a digit search match across field boundaries
        # (for example receipt 001 matching parts of staff phones).
        haystacks = [search_text(value) for value in values
                     if str(value or "").strip()]
        compact_haystacks = [
            re.sub(r"[^\w@]+", "", haystack, flags=re.UNICODE)
            for haystack in haystacks]
        digit_haystacks = [re.sub(r"\D", "", haystack)
                           for haystack in haystacks]
        for raw_term in search_text(query).split():
            term = raw_term.strip("#₹,;:()[]{}<>\"'")
            if not term:
                continue
            if term in ("rs", "inr", "rupees", "rupee"):
                continue
            if any(term in haystack for haystack in haystacks):
                continue
            compact_term = re.sub(r"[^\w@]+", "", term,
                                   flags=re.UNICODE)
            if compact_term and any(
                    compact_term in haystack
                    for haystack in compact_haystacks):
                continue
            digits = re.sub(r"\D", "", term)
            if digits and any(digits in haystack
                              for haystack in digit_haystacks):
                continue
            return False
        return bool(search_text(query))

    def all_language_labels(key):
        return [translate(code, key) for code in SEARCH_LANGUAGES]

    def search_result(title, subtitle, url, icon):
        return {"title": title, "subtitle": subtitle,
                "url": url, "icon": icon}

    def search_everything(account, query):
        """Grouped, account-scoped results for Search Everything."""
        lang = current_language()
        query = " ".join(str(query or "").split())[:100]
        groups = []

        def add_group(key, label_key, icon, results):
            groups.append({
                "key": key, "label": translate(lang, label_key),
                "icon": icon, "count": len(results),
                "results": results[:SEARCH_GROUP_LIMIT]})

        if not query:
            for key, label_key, icon in (
                    ("tenants", "search_tenants", "👥"),
                    ("rooms", "search_rooms", "🚪"),
                    ("staff", "search_staff", "🧑‍🍳"),
                    ("payments", "search_payments_receipts", "🧾"),
                    ("vacates", "search_vacates", "🧳"),
                    ("documents", "search_documents", "🪪")):
                add_group(key, label_key, icon, [])
            return groups

        # Tenants: name / phone / WhatsApp / email / room, including
        # removed tenants so old records and history stay findable.
        tenant_results = []
        for tenant in db().execute(
                """SELECT t.*, r.name AS room_name,
                      r.default_rent AS room_default_rent FROM tenants t
                   JOIN rooms r ON r.id = t.room_id
                   WHERE t.account_id = ?
                   ORDER BY t.active DESC, r.name, t.name""",
                (account["id"],)).fetchall():
            row = dict(tenant)
            whatsapp = whatsapp_number_for(row)
            status_key = "search_active" if row["active"] else "search_removed"
            values = [
                row["name"], row["phone"], f"+91{row['phone']}",
                whatsapp, f"+91{whatsapp}", row["whatsapp_phone"],
                row["email"], row["room_name"], row["rent"],
                f"{row['rent']:,}", row["deposit"], row["joining_date"],
                *all_language_labels(status_key),
                *all_language_labels("tenant"),
                *all_language_labels("whatsapp_number"),
            ]
            if not search_matches(query, values):
                continue
            contact = " · ".join(part for part in (
                row["room_name"], row["phone"],
                f"WhatsApp {whatsapp}" if whatsapp else "",
                row["email"] or "") if part)
            subtitle = (
                f"{contact} · {translate(lang, status_key)} · "
                f"{translate(lang, 'rent')} Rs {row['rent']:,}")
            if row["active"]:
                url = (url_for("room_detail", room_id=row["room_id"])
                       + f"#tenant-{row['id']}")
            else:
                url = url_for("tenants") + f"#tenant-{row['id']}"
            tenant_results.append(search_result(
                row["name"], subtitle, url, "👤"))
        add_group("tenants", "search_tenants", "👥", tenant_results)

        # Rooms: room number/name, floor, beds, rent and availability.
        room_results = []
        for room in room_availability(account)["rooms"]:
            availability_key = ("available" if room["is_available"]
                                else "full")
            values = [
                room["name"], room["floor"], room["capacity"],
                room["occupied"], room["vacant"], room["default_rent"],
                f"{room['default_rent']:,}",
                *all_language_labels("room"),
                *all_language_labels(availability_key),
                *all_language_labels("beds_available"),
                *all_language_labels("vacant"),
            ]
            if not search_matches(query, values):
                continue
            subtitle_parts = [
                room["floor"] or "",
                f"{room['occupied']} / {room['capacity']} "
                f"{translate(lang, 'beds')}",
                (f"{room['vacant']} {translate(lang, 'vacant')}"
                 if room["is_available"]
                 else translate(lang, "full")),
                f"Rs {room['default_rent']:,}",
            ]
            room_results.append(search_result(
                room["name"],
                " · ".join(part for part in subtitle_parts if part),
                url_for("room_detail", room_id=room["id"]), "🚪"))
        add_group("rooms", "search_rooms", "🚪", room_results)

        # Staff: name / role (all languages) / phone / WhatsApp.
        staff_results = []
        for member in db().execute(
                """SELECT * FROM staff WHERE account_id = ?
                   ORDER BY name""", (account["id"],)).fetchall():
            row = dict(member)
            whatsapp = whatsapp_number_for(row)
            role_key = "role_" + row["role"]
            values = [
                row["name"], row["role"], *all_language_labels(role_key),
                row["phone"], f"+91{row['phone']}", whatsapp,
                f"+91{whatsapp}", row["whatsapp_phone"],
                row["monthly_salary"], f"{row['monthly_salary']:,}",
                row["joining_date"], *all_language_labels("staff"),
            ]
            if not search_matches(query, values):
                continue
            subtitle = " · ".join(part for part in (
                translate(lang, role_key), row["phone"],
                f"WhatsApp {whatsapp}" if whatsapp else "",
                f"Rs {row['monthly_salary']:,}") if part)
            staff_results.append(search_result(
                row["name"], subtitle,
                url_for("staff") + f"#staff-{row['id']}", "🧑‍🍳"))
        add_group("staff", "search_staff", "🧑‍🍳", staff_results)

        # Payments & receipts: receipt number, amount, method,
        # reference, tenant, room, month and paid date.
        payment_results = []
        # "receipt 1", "receipt 001" and "#001" mean that exact
        # receipt number only, not every payment containing a 1.
        receipt_query = re.fullmatch(
            r"(?:receipt\s*)?#?0*(\d+)", query.casefold())
        exact_receipt_number = None
        if receipt_query and (
                query.casefold().startswith(("receipt", "#", "0"))):
            exact_receipt_number = int(receipt_query.group(1))
        for payment in db().execute(
                """SELECT p.*, t.name AS tenant_name, t.phone,
                          t.email, r.name AS room_name
                   FROM payments p
                   JOIN tenants t ON t.id = p.tenant_id
                   JOIN rooms r ON r.id = t.room_id
                   WHERE p.account_id = ?
                   ORDER BY p.paid_on DESC,
                            COALESCE(p.receipt_number, 0) DESC, p.id DESC""",
                (account["id"],)).fetchall():
            receipt_no = format_receipt_number(payment["receipt_number"])
            values = [
                receipt_no, f"receipt {receipt_no}", f"#{receipt_no}",
                payment["amount"], f"{payment['amount']:,}",
                f"Rs {payment['amount']:,}", payment["method"],
                payment["reference"], payment["tenant_name"],
                payment["room_name"], payment["phone"],
                f"+91{payment['phone']}",
                payment["email"], payment["month"],
                month_label(payment["month"], "en"),
                month_label(payment["month"], lang),
                payment["paid_on"], payment["email_status"],
                *all_language_labels("receipt"),
                *all_language_labels("amount_paid"),
            ]
            if exact_receipt_number is not None:
                if payment["receipt_number"] != exact_receipt_number:
                    continue
            elif not search_matches(query, values):
                continue
            subtitle_parts = [
                payment["tenant_name"], payment["room_name"],
                month_label(payment["month"], lang),
                f"{translate(lang, 'amount_paid')} "
                f"Rs {payment['amount']:,}",
                payment["method"] or "",
                payment["reference"] or "", payment["paid_on"] or "",
            ]
            payment_results.append(search_result(
                f"{translate(lang, 'receipt')} {receipt_no} - "
                f"{payment['tenant_name']}",
                " · ".join(part for part in subtitle_parts if part),
                url_for("receipt_send", payment_id=payment["id"]),
                "🧾"))
        add_group("payments", "search_payments_receipts", "🧾",
                  payment_results)

        # Vacate notices: tenant, room, dates, reason and status.
        vacate_results = []
        status_keys = {"active": "search_active",
                       "completed": "search_completed",
                       "cancelled": "search_cancelled"}
        for notice in vacate_notice_rows(account):
            status_key = status_keys.get(notice["status"],
                                         "search_active")
            values = [
                notice["tenant_name"], notice["room_name"],
                notice["phone"], f"+91{notice['phone']}",
                notice["vacating_date"],
                notice["notice_given_date"], notice["reason"],
                notice["status"], *all_language_labels(status_key),
                *all_language_labels("vacate_notice"),
                *all_language_labels("upcoming_vacates"),
                notice["deduction_note"], notice["refund"],
                f"{notice['refund']:,}",
            ]
            if not search_matches(query, values):
                continue
            subtitle_parts = [
                notice["room_name"],
                f"{translate(lang, 'vacating_date')}: "
                f"{notice['vacating_date']}",
                translate(lang, status_key), notice["reason"] or "",
            ]
            url = (url_for("vacates")
                   + f"#vacate-{notice['id']}")
            vacate_results.append(search_result(
                notice["tenant_name"],
                " · ".join(part for part in subtitle_parts if part),
                url, "🧳"))
        add_group("vacates", "search_vacates", "🧳", vacate_results)

        # Documents: type (Aadhaar / Passport Photo, all languages
        # plus common spellings), file name, tenant and room. The
        # result opens the document through the existing
        # account-ownership-checked view route.
        document_results = []
        document_labels = {
            "aadhaar": "aadhaar_card",
            "passport_photo": "passport_photo",
            "photo": "passport_photo",
            "agreement": "doc_agreement",
            "other": "doc_other",
        }
        document_synonyms = {
            "aadhaar": "aadhaar aadhar adhar id card",
            "passport_photo": "passport photo photograph",
            "photo": "passport photo photograph",
            "agreement": "agreement",
            "other": "other document",
        }
        for document in db().execute(
                """SELECT d.*, t.name AS tenant_name,
                          t.active AS tenant_active,
                          r.name AS room_name
                   FROM tenant_documents d
                   JOIN tenants t ON t.id = d.tenant_id
                   JOIN rooms r ON r.id = t.room_id
                   WHERE d.account_id = ?
                   ORDER BY d.uploaded_at DESC, d.id DESC""",
                (account["id"],)).fetchall():
            label_key = document_labels.get(document["doc_type"],
                                            "doc_other")
            values = [
                document["doc_type"], document_synonyms.get(
                    document["doc_type"], ""),
                *all_language_labels(label_key),
                *all_language_labels("documents"),
                document["original_name"], document["tenant_name"],
                document["room_name"], document["uploaded_at"],
            ]
            if not search_matches(query, values):
                continue
            subtitle = " · ".join(part for part in (
                document["tenant_name"], document["room_name"],
                document["original_name"],
                str(document["uploaded_at"] or "")[:10]) if part)
            document_results.append(search_result(
                f"{translate(lang, label_key)} - "
                f"{document['tenant_name']}",
                subtitle,
                url_for("view_document", document_id=document["id"]),
                "🪪"))
        add_group("documents", "search_documents", "🪪",
                  document_results)
        return groups

    def recent_searches(account):
        """Recent searches for this account in this login session."""
        stored = session.get("recent_searches") or {}
        if not isinstance(stored, dict):
            return []
        values = stored.get(str(account["id"])) or []
        return [str(value) for value in values if str(value).strip()][:8]

    def remember_search(account, query):
        query = " ".join(str(query or "").split())[:100]
        if not query:
            return
        stored = session.get("recent_searches") or {}
        if not isinstance(stored, dict):
            stored = {}
        values = [value for value in recent_searches(account)
                  if value.casefold() != query.casefold()]
        stored[str(account["id"])] = [query] + values[:7]
        session["recent_searches"] = stored
        session.permanent = True

    @app.route("/search")
    @login_required
    def search():
        account = current_account()
        query = " ".join(request.args.get("q", "").split())[:100]
        if query:
            remember_search(account, query)
        groups = search_everything(account, query)
        return render_template(
            "search.html", query=query, groups=groups,
            total=sum(group["count"] for group in groups),
            recent_searches=recent_searches(account))

    @app.route("/search.json")
    @login_required
    def search_json():
        account = current_account()
        query = " ".join(request.args.get("q", "").split())[:100]
        groups = search_everything(account, query)
        return jsonify({
            "query": query, "groups": groups,
            "total": sum(group["count"] for group in groups)})

    @app.route("/search/recent/clear", methods=["POST"])
    @login_required
    def clear_recent_searches():
        account = current_account()
        stored = session.get("recent_searches") or {}
        if isinstance(stored, dict):
            stored.pop(str(account["id"]), None)
            session["recent_searches"] = stored
            session.permanent = True
        return redirect(url_for("search"))

    # ---------- reminders ----------
    @app.route("/reminders")
    @login_required
    def reminders():
        account = current_account()
        month = selected_month()
        kind = request.args.get("kind") or reminder_kind(
            today(), month, account["due_day"]) or "overdue"
        rows = reminder_recipients(tenant_rows(account, month), kind)
        for row in rows:
            row["message"] = reminder_message(
                row, account["pg_name"], month,
                effective_due_day(account, row), kind,
                lang=current_language())
            row["whatsapp"] = whatsapp_link(row["whatsapp_number"], row["message"])
            row["sms"] = sms_link(row["phone"], row["message"])
            row["call"] = tel_link(row["phone"])
            row["email_link"] = email_link(
                row.get("email"),
                f"{account['pg_name']} - Rent reminder - "
                f"{month_label(month, 'en')}", row["message"])
        return render_template(
            "reminders.html", rows=rows, kind=kind, month=month,
            queue_count=sum(1 for row in tenant_rows(account, month)
                            if row["balance"] > 0),
            smtp_status=smtp_status(),
            sms_status=sms_status(dict(account)),
            month_label=month_label(month, current_language()))


    def reminder_queue_state(account, month, reset=False):
        """Phone Remind All queue, saved in the login session.

        Snapshot is every unpaid tenant for the month, sorted by room
        then name (tenant_rows order). Paid tenants are never queued;
        if a queued tenant pays while the owner is part-way through,
        they are skipped automatically. New unpaid tenants are added
        to the end. Leaving and returning resumes at the same tenant.
        """
        all_rows = tenant_rows(account, month)
        unpaid = [row for row in all_rows if row["balance"] > 0]
        queues = dict(session.get("reminder_queues") or {})
        key = f"{account['id']}:{month}"
        state = None if reset else queues.get(key)
        if not isinstance(state, dict):
            state = {"tenant_ids": [row["id"] for row in unpaid],
                     "index": 0, "statuses": {}}
        else:
            state = {"tenant_ids": list(state.get("tenant_ids") or []),
                     "index": int(state.get("index") or 0),
                     "statuses": dict(state.get("statuses") or {})}
            known = set(state["tenant_ids"])
            for row in unpaid:
                if row["id"] not in known:
                    state["tenant_ids"].append(row["id"])
                    known.add(row["id"])
        by_id = {row["id"]: row for row in all_rows}
        # Drop tenants removed from the PG; keep paid tenants in the
        # list only so progress/completion counts stay understandable.
        state["tenant_ids"] = [tenant_id for tenant_id in state["tenant_ids"]
                               if tenant_id in by_id]
        state["index"] = min(max(state["index"], 0),
                             len(state["tenant_ids"]))
        while state["index"] < len(state["tenant_ids"]):
            tenant_id = state["tenant_ids"][state["index"]]
            if by_id[tenant_id]["balance"] > 0:
                break
            state["statuses"][str(tenant_id)] = "paid"
            state["index"] += 1
        queues[key] = state
        session["reminder_queues"] = queues
        session.permanent = True
        session.modified = True
        items = []
        for position, tenant_id in enumerate(state["tenant_ids"]):
            row = dict(by_id[tenant_id])
            row["queue_position"] = position + 1
            row["queue_status"] = state["statuses"].get(
                str(tenant_id),
                "current" if position == state["index"] else "waiting")
            items.append(row)
        return state, items

    def queue_message(account, row, month, kind):
        """Personalised queue message: name + room, then exact reminder."""
        return (f"Hi {row['name']} ({row['room_name']}),\n"
                + reminder_message(
                    row, account["pg_name"], month,
                    effective_due_day(account, row),
                    kind, lang=current_language()))

    @app.route("/reminders/queue")
    @login_required
    def reminder_queue():
        """One unpaid tenant at a time, made for tapping on a phone."""
        account = current_account()
        month = selected_month()
        kind = request.args.get("kind") or reminder_kind(
            today(), month, account["due_day"]) or "overdue"
        state, items = reminder_queue_state(account, month)
        current = (items[state["index"]]
                   if state["index"] < len(items) else None)
        if current is not None:
            current["message"] = queue_message(account, current, month, kind)
            current["whatsapp"] = whatsapp_link(
                current["whatsapp_number"], current["message"])
            current["sms"] = sms_link(current["phone"], current["message"])
            current["call"] = tel_link(current["phone"])
            current["email_link"] = email_link(
                current.get("email"),
                f"{account['pg_name']} - Rent reminder - "
                f"{month_label(month, 'en')}", current["message"])
        counts = {
            "reminded": sum(1 for item in items
                            if item["queue_status"] == "reminded"),
            "skipped": sum(1 for item in items
                           if item["queue_status"] == "skipped"),
            "paid": sum(1 for item in items
                        if item["queue_status"] == "paid"),
        }
        return render_template(
            "reminder_queue.html", items=items, current=current,
            state=state, counts=counts, kind=kind, month=month,
            smtp_status=smtp_status(),
            month_label=month_label(month, current_language()))

    @app.route("/reminders/queue/action", methods=["POST"])
    @login_required
    def reminder_queue_action():
        """Skip / Next / Mark reminded / email / restart for the queue."""
        account = current_account()
        month = request.form.get("month") or current_month(today())
        kind = request.form.get("kind") or "overdue"
        action = request.form.get("action") or ""
        if action == "restart":
            reminder_queue_state(account, month, reset=True)
            return redirect(url_for("reminder_queue", month=month, kind=kind))
        state, items = reminder_queue_state(account, month)
        if state["index"] >= len(items):
            return redirect(url_for("reminder_queue", month=month, kind=kind))
        current = items[state["index"]]
        try:
            tenant_id = int(request.form.get("tenant_id") or 0)
        except ValueError:
            tenant_id = 0
        if tenant_id != current["id"]:
            # Stale phone tab / double tap: resume at the real current
            # tenant instead of skipping somebody by mistake.
            return redirect(url_for("reminder_queue", month=month, kind=kind))
        if action == "email":
            if current.get("email") and smtp_status()["configured"]:
                message = queue_message(account, current, month, kind)
                subject = (f"{account['pg_name']} - Rent reminder - "
                           f"{month_label(month, 'en')}")
                result = email_checklist(
                    current, subject, message, lang=current_language())
                flash(result["detail"])
            else:
                flash("Use the Send by email button: your mail app opens "
                      "with the message ready, and email is not sent "
                      "until you press Send there.")
            return redirect(url_for("reminder_queue", month=month, kind=kind))
        if action in ("done", "next", "skip"):
            state["statuses"][str(current["id"])] = (
                "skipped" if action == "skip" else "reminded")
            state["index"] += 1
            queues = dict(session.get("reminder_queues") or {})
            queues[f"{account['id']}:{month}"] = state
            session["reminder_queues"] = queues
            session.permanent = True
            session.modified = True
        return redirect(url_for("reminder_queue", month=month, kind=kind))

    def reminder_result(account, row, month, kind):
        """One tenant: manual WhatsApp/SMS + email checklist.

        Email is sent automatically only when SMTP is configured;
        otherwise the checklist gives a mailto Send by email button
        and says email was not sent yet.
        """
        lang = current_language()
        message = reminder_message(
            row, account["pg_name"], month,
            effective_due_day(account, row), kind,
            lang=lang)
        subject = (f"{account['pg_name']} - Rent reminder - "
                   f"{month_label(month, 'en')}")
        return {
            "name": row["name"], "room_name": row["room_name"],
            "balance": row["balance"], "message": message,
            "checklist": (manual_whatsapp_or_fallback(row, message, lang=lang)
                          + [email_checklist(row, subject, message, lang=lang)]),
            "call": tel_link(row.get("phone")),
        }

    @app.route("/reminders/send", methods=["POST"])
    @login_required
    def send_reminder():
        """Prepare manual WhatsApp reminder; email auto-sends if SMTP set."""
        account = current_account()
        month = request.form.get("month") or current_month()
        kind = request.form.get("kind") or "overdue"
        tenant_id = int(request.form.get("tenant_id") or 0)
        rows = [row for row in tenant_rows(account, month)
                if row["id"] == tenant_id and row["balance"] > 0]
        if not rows:
            flash("That tenant has no pending rent for this month, "
                  "so no reminder was prepared or emailed.")
            return redirect(url_for("reminders", month=month, kind=kind))
        results = [reminder_result(account, rows[0], month, kind)]
        return render_template(
            "reminder_send.html", results=results, month=month,
            month_label=month_label(month, current_language()), kind=kind, send_all=False)

    @app.route("/reminders/send-all", methods=["POST"])
    @login_required
    def send_reminder_all():
        """Prepare manual WhatsApp reminders; email auto-sends if SMTP set."""
        account = current_account()
        month = request.form.get("month") or current_month()
        kind = request.form.get("kind") or "overdue"
        rows = reminder_recipients(tenant_rows(account, month), kind)
        results = [reminder_result(account, row, month, kind)
                   for row in rows]
        return render_template(
            "reminder_send.html", results=results, month=month,
            month_label=month_label(month, current_language()), kind=kind, send_all=True)

    @app.route("/reminders/sms-all", methods=["POST"])
    @login_required
    def send_reminder_sms_all():
        """Send automatic message to pending tenants only."""
        account = current_account()
        month = request.form.get("month") or current_month()
        kind = request.form.get("kind") or "overdue"
        result = send_automatic_reminder_sms(account, month, kind)
        if result["sent"]:
            flash(f"Automatic message: {result['sent']} sent.")
        elif result["skipped"]:
            flash("Already sent today.")
        elif result["failed"]:
            flash("Automatic message not ready.")
        else:
            flash("No pending tenants.")
        return redirect(url_for("reminders", month=month, kind=kind))

    @app.route("/reminders/sms-one", methods=["POST"])
    @login_required
    def send_reminder_sms_one():
        """Automatic SMS to one pending tenant."""
        account = current_account()
        month = request.form.get("month") or current_month()
        kind = request.form.get("kind") or "overdue"
        try:
            tenant_id = int(request.form.get("tenant_id") or 0)
        except ValueError:
            tenant_id = 0
        rows = [row for row in tenant_rows(account, month)
                if row["id"] == tenant_id and row["balance"] > 0]
        if not rows:
            flash("That tenant has no pending rent, so no SMS was sent.")
            return redirect(url_for("reminders", month=month, kind=kind))
        try:
            flash(send_reminder_sms(account, rows[0], month, kind))
        except Exception as error:
            flash(f"SMS not sent. {error}")
        return redirect(url_for("reminders", month=month, kind=kind))

    @app.route("/cron/sms-reminders", methods=["POST"])
    def cron_sms_reminders():
        """Daily automatic reminders, called by the host's cron job.

        Protected by the CRON_SECRET server environment variable
        (header X-Cron-Secret). Sends only for accounts that turned
        automatic SMS reminders on, only to unpaid tenants, and
        sms_log stops a second run the same day sending duplicates.
        """
        secret = os.environ.get("CRON_SECRET", "")
        if not secret or request.headers.get("X-Cron-Secret") != secret:
            return jsonify(status="unauthorized"), 401
        month = current_month(today())
        totals = {"sent": 0, "failed": 0, "skipped": 0, "accounts": 0}
        for account in db().execute(
                """SELECT * FROM accounts WHERE sms_auto_reminders = 1
                   AND sms_provider != 'off' AND is_demo = 0""").fetchall():
            kind = reminder_kind(today(), month, account["due_day"])
            if kind is None:
                continue
            totals["accounts"] += 1
            result = send_automatic_reminder_sms(account, month, kind)
            for key in ("sent", "failed", "skipped"):
                totals[key] += result[key]
        return jsonify(status="ok", **totals)


    # ---------- tenant document files (internal routes) ----------
    # No separate Documents page/button: upload happens in Add/Edit
    # tenant forms above. These routes only view/download/delete an
    # existing document after checking account ownership.
    def owned_document(account, document_id):
        return db().execute(
            """SELECT d.*, t.name AS tenant_name FROM tenant_documents d
               JOIN tenants t ON t.id = d.tenant_id
               WHERE d.id = ? AND d.account_id = ?""",
            (document_id, account["id"])).fetchone()

    @app.route("/documents/<int:document_id>/view")
    @login_required
    def view_document(document_id):
        account = current_account()
        document = owned_document(account, document_id)
        if document is None:
            return "Document not found", 404
        path = document_path(account["id"], document["tenant_id"],
                             document["stored_name"])
        if not os.path.isfile(path):
            return "Document file missing", 404
        return send_file(path, mimetype=document["content_type"],
                         download_name=document["original_name"],
                         as_attachment=False)

    @app.route("/documents/<int:document_id>/download")
    @login_required
    def download_document(document_id):
        account = current_account()
        document = owned_document(account, document_id)
        if document is None:
            return "Document not found", 404
        path = document_path(account["id"], document["tenant_id"],
                             document["stored_name"])
        if not os.path.isfile(path):
            return "Document file missing", 404
        return send_file(path, mimetype=document["content_type"],
                         download_name=document["original_name"],
                         as_attachment=True)

    @app.route("/documents/<int:document_id>/delete", methods=["POST"])
    @login_required
    def delete_document(document_id):
        account = current_account()
        document = owned_document(account, document_id)
        if document is None:
            flash("Document not found.")
            return redirect(url_for("tenants"))
        path = document_path(account["id"], document["tenant_id"],
                             document["stored_name"])
        db().execute(
            "DELETE FROM tenant_documents WHERE id = ? AND account_id = ?",
            (document_id, account["id"]))
        db().commit()
        try:
            os.remove(path)
        except OSError:
            pass
        flash(f"Document deleted: {document['original_name']} "
              f"({document['tenant_name']}).")
        return redirect(url_for("tenants"))

    # ---------- reports ----------
    @app.route("/reports/pending.csv")
    @login_required
    def pending_csv():
        account = current_account()
        month = canonical_month(selected_month())
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["Tenant", "Room", "Phone", "WhatsApp",
                         "Rent", "Paid", "Balance", "Status"])
        for row in tenant_rows(account, month):
            if row["balance"] > 0:
                writer.writerow([row["name"], row["room_name"], row["phone"],
                                 row["whatsapp_number"] or "Not on WhatsApp",
                                 row["rent"], row["paid"],
                                 row["balance"], row["status"]])
        return download_response(
            output.getvalue().encode("utf-8-sig"),
            f"pending-{month}.csv", "text/csv; charset=utf-8")

    # ---------- settings ----------
    @app.route("/settings", methods=["GET", "POST"])
    @login_required
    def settings():
        account = current_account()
        if request.method == "POST":
            db().execute(
                """UPDATE accounts
                   SET owner_name = ?, pg_name = ?, due_day = ?,
                       notice_period_days = ?, language = ?
                   WHERE id = ?""",
                (request.form.get("owner_name", account["owner_name"] or "").strip(),
                 request.form.get("pg_name", account["pg_name"]).strip(),
                 min(max(int(request.form.get("due_day") or 6), 1), 28),
                 min(max(int(request.form.get("notice_period_days")
                             or account["notice_period_days"] or 30),
                         0), 365),
                 normalise_language(request.form.get(
                     "language", current_language())),
                 account["id"]))
            session["language"] = normalise_language(
                request.form.get("language", current_language()))
            db().commit()
            flash("Settings saved.")
            return redirect(url_for("settings"))
        return render_template(
            "settings.html", smtp_status=smtp_status(),
            sms_status=sms_status(dict(account)),
            sms_providers=PROVIDERS, sms_labels=PROVIDER_LABELS)

    @app.route("/settings/sms", methods=["POST"])
    @login_required
    def settings_sms():
        """Save non-secret SMS settings. The API key is never accepted
        here; it lives only in server environment variables."""
        account = current_account()
        provider = (request.form.get("sms_provider") or "smsgate_cloud").strip().lower()
        if provider not in PROVIDERS or provider == "off":
            provider = "smsgate_cloud"
        sender_id = re.sub(r"[^A-Za-z0-9]", "",
                           request.form.get("sms_sender_id", account["sms_sender_id"] or ""))[:6].upper()
        generic_url = request.form.get("sms_generic_url", account["sms_generic_url"] or "").strip()
        if generic_url and provider == "generic" and not \
                generic_url.lower().startswith("https://"):
            flash("Not saved.")
            return redirect(url_for("settings"))
        if generic_url and provider == "smsgate_local" and not \
                generic_url.lower().startswith(("http://", "https://")):
            flash("Not saved.")
            return redirect(url_for("settings"))
        db().execute(
            """UPDATE accounts SET sms_provider = ?, sms_sender_id = ?,
               sms_reminder_template_id = ?, sms_receipt_template_id = ?,
               sms_generic_url = ?, sms_auto_reminders = ?,
               sms_auto_receipt = ? WHERE id = ?""",
            (provider, sender_id,
             request.form.get("sms_reminder_template_id", account["sms_reminder_template_id"] or "").strip()[:64],
             request.form.get("sms_receipt_template_id", account["sms_receipt_template_id"] or "").strip()[:64],
             generic_url[:300],
             1 if request.form.get("sms_auto_reminders") else 0,
             1 if (request.form.get("sms_auto_receipt")
                   or request.form.get("sms_auto_reminders")) else 0,
             account["id"]))
        db().commit()
        flash("Saved.")
        return redirect(url_for("settings"))

    @app.route("/settings/sms/test", methods=["POST"])
    @login_required
    def settings_sms_test():
        """Send one test SMS to the owner's own number.

        Only works with the owner's provider account/key/balance;
        this uses about Rs 0.25 of their credit after free credit.
        """
        account = current_account()
        phone = request.form.get("test_phone", "")
        message = (f"This is from \"{account['pg_name']}\". "
                   "Automatic SMS test from PG Rent Manager. "
                   "If you got this, SMS is working.")
        variables = [account["pg_name"], month_label(current_month(), "en"),
                     "0", "today"]
        try:
            flash(send_sms(account_sms_settings(account, "reminder"),
                           phone, message, variables,
                           transport=sms_transport()))
        except Exception as error:
            flash(f"Test SMS not sent. {error}")
        return redirect(url_for("settings"))

    @app.route("/settings/clear-data", methods=["POST"])
    @login_required
    def clear_data():
        """Remove all rooms/tenants/payments added by mistake.

        Normal account: data is cleared, account and settings stay.
        Demo account: demo data is removed and fresh demo data is seeded.
        The page asks for confirmation naming the PG before this runs.
        """
        account = current_account()
        for table in ("vacate_notices", "tenant_documents", "payments",
                      "tenants", "rooms",
                      "staff_advances", "staff_salary_settlements", "staff"):
            db().execute(f"DELETE FROM {table} WHERE account_id = ?",
                         (account["id"],))
        if account["is_demo"]:
            db().execute("DELETE FROM accounts WHERE id = ?", (account["id"],))
            db().commit()
            shutil.rmtree(os.path.join(app.config["UPLOAD_FOLDER"],
                                       str(account["id"])),
                          ignore_errors=True)
            seed_demo(app.config["DATABASE"], app.config["UPLOAD_FOLDER"])
            demo_account = db().execute(
                "SELECT id FROM accounts WHERE identifier = ?",
                (DEMO_IDENTIFIER,)).fetchone()
            session["account_id"] = demo_account["id"]
            flash("Demo data removed and fresh demo data added.")
        else:
            db().commit()
            shutil.rmtree(os.path.join(app.config["UPLOAD_FOLDER"],
                                       str(account["id"])),
                          ignore_errors=True)
            flash(f"All rooms, tenants and payments removed from "
                  f"{account['pg_name']}. Your account is still active; "
                  "add your first room to start again.")
        return redirect(url_for("dashboard"))


    return app


def seed_demo(db_path, upload_folder=None):
    """Seed Sunrise PG demo data once. Demo is its own separate account,
    so demo rooms/tenants never appear inside a created account."""
    conn = connect(db_path)
    existing = conn.execute(
        "SELECT id, owner_name FROM accounts "
        "WHERE identifier = ?",
        (DEMO_IDENTIFIER,)).fetchone()
    def seed_demo_staff(account_id):
        """Sample staff for the demo PG only, once."""
        if not conn.execute(
                "SELECT COUNT(*) AS n FROM staff WHERE account_id = ?",
                (account_id,)).fetchone()["n"]:
            demo_staff = [
                ("Ramesh Kumar", "cook", "9876543230", 18000),
                ("Anita Kumari", "helper", "9876543233", 10000),
                ("Sunita Devi", "cleaner", "9876543231", 12000),
                ("Prakash Singh", "security", "9876543232", 15000),
            ]
            for name, role, phone, salary in demo_staff:
                conn.execute(
                    """INSERT INTO staff
                       (account_id, name, role, phone, phone_on_whatsapp,
                        monthly_salary, joining_date)
                       VALUES (?, ?, ?, ?, 1, ?, ?)""",
                    (account_id, name, role, phone, salary,
                     date.today().replace(day=1).isoformat()))
        elif not conn.execute(
                "SELECT COUNT(*) AS n FROM staff "
                "WHERE account_id = ? AND role = 'helper'",
                (account_id,)).fetchone()["n"]:
            # Existing demo databases predate the Helper role.
            conn.execute(
                """INSERT INTO staff
                   (account_id, name, role, phone, phone_on_whatsapp,
                    monthly_salary, joining_date)
                   VALUES (?, ?, ?, ?, 1, ?, ?)""",
                (account_id, "Anita Kumari", "helper", "9876543233",
                 10000, date.today().replace(day=1).isoformat()))
        # Sample advance so the feature is visible immediately:
        # Prakash Singh salary Rs 15,000, took Rs 1,000, remaining
        # salary to pay Rs 14,000.
        if not conn.execute(
                "SELECT COUNT(*) AS n FROM staff_advances "
                "WHERE account_id = ?", (account_id,)).fetchone()["n"]:
            prakash = conn.execute(
                "SELECT id FROM staff WHERE account_id = ? AND name = ?",
                (account_id, "Prakash Singh")).fetchone()
            if prakash:
                conn.execute(
                    """INSERT INTO staff_advances
                       (account_id, staff_id, month, amount, taken_on, note)
                       VALUES (?, ?, ?, 1000, ?, 'Demo advance')""",
                    (account_id, prakash["id"], current_month(),
                     date.today().isoformat()))
    def seed_demo_vacate(account_id):
        """Sample vacate notice for the demo PG only, once: Priya Nair
        gave notice today and vacates after the 30-day notice period,
        so Upcoming vacates + deposit refund are visible immediately."""
        if conn.execute(
                "SELECT COUNT(*) AS n FROM vacate_notices "
                "WHERE account_id = ?", (account_id,)).fetchone()["n"]:
            return
        priya = conn.execute(
            "SELECT id FROM tenants WHERE account_id = ? AND name = ? "
            "AND active = 1", (account_id, "Priya Nair")).fetchone()
        if priya:
            conn.execute(
                """INSERT INTO vacate_notices
                   (account_id, tenant_id, notice_given_date,
                    vacating_date, reason)
                   VALUES (?, ?, ?, ?, 'Demo vacate notice')""",
                (account_id, priya["id"], date.today().isoformat(),
                 (date.today() + timedelta(days=30)).isoformat()))
    if existing:
        if not existing["owner_name"]:
            conn.execute("UPDATE accounts SET owner_name = ? WHERE id = ?",
                         ("Demo Owner", existing["id"]))
        seed_demo_staff(existing["id"])
        seed_demo_vacate(existing["id"])
        conn.commit()
        conn.close()
        return
    cursor = conn.execute(
        """INSERT INTO accounts
           (owner_name, pg_name, identifier, password_hash, due_day,
            is_demo)
           VALUES (?, ?, ?, ?, 6, 1)""",
        ("Demo Owner", "Sunrise PG, Bengaluru (Demo)", DEMO_IDENTIFIER,
         generate_password_hash("Demo@123")))
    account_id = cursor.lastrowid
    demo_rooms = [("Room 101", "1st floor", 4, 7000), ("Room 102", "1st floor", 3, 7500),
                  ("Room 201", "2nd floor", 3, 8000), ("Room 202", "2nd floor", 4, 9000)]  # 2 vacant beds: shows Availability
    room_ids = {}
    for name, floor, capacity, rent in demo_rooms:
        room_ids[name] = conn.execute(
            """INSERT INTO rooms (account_id, name, floor, capacity, default_rent)
               VALUES (?, ?, ?, ?, ?)""",
            (account_id, name, floor, capacity, rent)).lastrowid
    demo_tenants = [
        ("Room 101", "Rahul Verma", "9876543210", 7000, "full"),
        ("Room 101", "Arjun Nair", "9876543211", 7000, "full"),
        ("Room 101", "Vikram Rao", "9876543212", 7000, "full"),
        ("Room 101", "Kiran Kumar", "9876543213", 7000, "none"),
        ("Room 102", "Sneha Patil", "9876543214", 7500, "full"),
        ("Room 102", "Divya Shetty", "9876543215", 7500, "full"),
        ("Room 102", "Kavya Menon", "9876543216", 7500, "partial"),
        ("Room 201", "Rohan Das", "9876543217", 8000, "full"),
        ("Room 201", "Imran Khan", "9876543218", 8000, "none"),
        ("Room 201", "Nikhil Jain", "9876543219", 8000, "full"),
        ("Room 202", "Ananya Iyer", "9876543220", 9000, "full"),
        ("Room 202", "Priya Nair", "9876543221", 9000, "none"),
    ]
    month = current_month()
    demo_receipt_number = 0
    for room_name, name, phone, rent, paid_state in demo_tenants:
        tenant_id = conn.execute(
            """INSERT INTO tenants
               (account_id, room_id, name, phone, rent, deposit, joining_date)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (account_id, room_ids[room_name], name, phone, rent, rent,
             date.today().replace(day=1).isoformat())).lastrowid
        if paid_state == "full":
            amount = rent
        elif paid_state == "partial":
            amount = 2000
        else:
            amount = 0
        if amount:
            # Demo receipts are numbered chronologically from 001.
            demo_receipt_number += 1
            conn.execute(
                """INSERT INTO payments
                   (account_id, tenant_id, month, amount, method, reference,
                    paid_on, receipt_number)
                   VALUES (?, ?, ?, ?, 'UPI', 'DEMO', ?, ?)""",
                (account_id, tenant_id, month, amount,
                 date.today().isoformat(), demo_receipt_number))
    seed_demo_staff(account_id)
    seed_demo_vacate(account_id)
    conn.execute(
        "UPDATE accounts SET next_receipt_number = ? WHERE id = ?",
        (demo_receipt_number + 1, account_id))
    # Demo contact variety: Kiran's number is not on WhatsApp (SMS/call/copy
    # fallback instead); Priya has a separate WhatsApp number.
    conn.execute(
        """UPDATE tenants SET phone_on_whatsapp = 0
           WHERE account_id = ? AND name = 'Kiran Kumar'""",
        (account_id,))
    conn.execute(
        """UPDATE tenants SET phone_on_whatsapp = 0, whatsapp_phone = ?
           WHERE account_id = ? AND name = 'Priya Nair'""",
        ("9876543299", account_id))
    # One clearly labelled demo document so owners can see how tenant
    # documents work. It is a sample PDF, not a real ID document.
    if upload_folder:
        rahul = conn.execute(
            "SELECT id FROM tenants WHERE account_id = ? AND name = ?",
            (account_id, "Rahul Verma")).fetchone()
        if rahul:
            folder = os.path.join(upload_folder, str(account_id),
                                  str(rahul["id"]))
            os.makedirs(folder, exist_ok=True)
            stored_name = uuid.uuid4().hex + ".pdf"
            demo_pdf = (b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>"
                        b"endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>"
                        b"endobj\n3 0 obj<</Type/Page/Parent 2 0 R"
                        b"/MediaBox[0 0 612 792]>>endobj\ntrailer"
                        b"<</Root 1 0 R>>\n%%EOF\n")
            with open(os.path.join(folder, stored_name), "wb") as fh:
                fh.write(demo_pdf)
            conn.execute(
                """INSERT INTO tenant_documents
                   (account_id, tenant_id, doc_type, original_name,
                    stored_name, content_type, size_bytes, is_demo)
                   VALUES (?, ?, 'aadhaar', ?, ?, 'application/pdf', ?, 1)""",
                (account_id, rahul["id"],
                 "DEMO-aadhaar-sample-not-real.pdf", stored_name,
                 len(demo_pdf)))
    conn.commit()
    conn.close()


app = create_app()

if __name__ == "__main__":
    # Local: python app.py  -> http://127.0.0.1:5000
    # Hosted: the host sets PORT; debug stays off unless FLASK_DEBUG=1.
    port = int(os.environ.get("PORT", "5000"))
    debug = os.environ.get("FLASK_DEBUG", "").lower() in ("1", "true", "yes")
    app.run(host="0.0.0.0" if "PORT" in os.environ else "127.0.0.1",
            port=port, debug=debug)
