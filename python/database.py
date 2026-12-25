"""SQLite database helpers for PG Rent Manager.

One small file so the schema is easy to read and explain:
accounts -> rooms -> tenants -> payments. Every row carries account_id,
so one owner's data can never appear in another owner's account.
"""
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_name TEXT DEFAULT '',
    pg_name TEXT NOT NULL,
    identifier TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    due_day INTEGER DEFAULT 6,
    notice_period_days INTEGER DEFAULT 30,
    language TEXT DEFAULT 'en',
    next_receipt_number INTEGER NOT NULL DEFAULT 1,
    sms_provider TEXT DEFAULT 'smsgate_cloud',
    sms_sender_id TEXT DEFAULT '',
    sms_reminder_template_id TEXT DEFAULT '',
    sms_receipt_template_id TEXT DEFAULT '',
    sms_generic_url TEXT DEFAULT '',
    sms_auto_reminders INTEGER DEFAULT 1,
    sms_auto_receipt INTEGER DEFAULT 1,
    is_demo INTEGER DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS rooms (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name TEXT NOT NULL,
    floor TEXT DEFAULT '',
    capacity INTEGER NOT NULL DEFAULT 1,
    default_rent INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS tenants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    room_id INTEGER NOT NULL REFERENCES rooms(id),
    name TEXT NOT NULL,
    phone TEXT DEFAULT '',
    phone_on_whatsapp INTEGER DEFAULT 1,
    whatsapp_phone TEXT DEFAULT '',
    email TEXT DEFAULT '',
    rent INTEGER NOT NULL DEFAULT 0,
    deposit INTEGER NOT NULL DEFAULT 0,
    joining_date TEXT DEFAULT '',
    personal_due_day INTEGER,
    active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS tenant_documents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    doc_type TEXT NOT NULL DEFAULT 'other',
    original_name TEXT NOT NULL,
    stored_name TEXT NOT NULL,
    content_type TEXT DEFAULT '',
    size_bytes INTEGER DEFAULT 0,
    is_demo INTEGER DEFAULT 0,
    uploaded_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'other',
    phone TEXT DEFAULT '',
    phone_on_whatsapp INTEGER DEFAULT 1,
    whatsapp_phone TEXT DEFAULT '',
    monthly_salary INTEGER NOT NULL DEFAULT 0,
    joining_date TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS staff_advances (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    month TEXT NOT NULL,
    amount INTEGER NOT NULL,
    taken_on TEXT NOT NULL,
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS staff_salary_settlements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    staff_id INTEGER NOT NULL REFERENCES staff(id),
    month TEXT NOT NULL,
    salary_amount INTEGER NOT NULL DEFAULT 0,
    advances_total INTEGER NOT NULL DEFAULT 0,
    remaining_paid INTEGER NOT NULL DEFAULT 0,
    settled_on TEXT DEFAULT CURRENT_DATE,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, staff_id, month)
);
CREATE TABLE IF NOT EXISTS vacate_notices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    notice_given_date TEXT NOT NULL,
    vacating_date TEXT NOT NULL,
    reason TEXT DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    deductions INTEGER NOT NULL DEFAULT 0,
    deduction_note TEXT DEFAULT '',
    pending_rent INTEGER,
    refund_amount INTEGER,
    refund_paid INTEGER NOT NULL DEFAULT 0,
    refund_paid_on TEXT DEFAULT '',
    refund_method TEXT DEFAULT '',
    completed_on TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    month TEXT NOT NULL,
    amount INTEGER NOT NULL,
    method TEXT DEFAULT 'UPI',
    reference TEXT DEFAULT '',
    paid_on TEXT DEFAULT CURRENT_DATE,
    email_status TEXT DEFAULT '',
    email_sent_at TEXT DEFAULT '',
    email_note TEXT DEFAULT '',
    sms_status TEXT DEFAULT '',
    sms_sent_at TEXT DEFAULT '',
    sms_note TEXT DEFAULT '',
    receipt_number INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Automatic SMS (optional, paid): non-secret provider settings live on
-- the account; the API key itself is only a server environment variable.
-- sms_log stops the daily reminder job sending the same reminder twice.
CREATE TABLE IF NOT EXISTS sms_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    tenant_id INTEGER NOT NULL REFERENCES tenants(id),
    month TEXT NOT NULL,
    kind TEXT NOT NULL,
    sent_on TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'sent',
    note TEXT DEFAULT '',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(account_id, tenant_id, month, kind, sent_on)
);
"""


def connect(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(db_path):
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    # Migration for databases created before the Owner name field existed:
    # add the column with an empty default so old/demo accounts keep working.
    columns = [row["name"] for row in conn.execute("PRAGMA table_info(accounts)")]
    if "owner_name" not in columns:
        conn.execute("ALTER TABLE accounts ADD COLUMN owner_name TEXT DEFAULT ''")
    # Migration for the language switcher (en/hi/kn/te/ta).
    if "language" not in columns:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN language TEXT DEFAULT 'en'")
    # Migration for tenant contact options: some tenants give a number that
    # is not on WhatsApp, or a separate WhatsApp number. Tenant email is
    # optional and used for email receipts/reminders when present.
    tenant_columns = [row["name"] for row in conn.execute("PRAGMA table_info(tenants)")]
    for column, definition in (
            ("phone_on_whatsapp", "INTEGER DEFAULT 1"),
            ("whatsapp_phone", "TEXT DEFAULT ''"),
            ("email", "TEXT DEFAULT ''"),
            ("personal_due_day", "INTEGER")):
        if column not in tenant_columns:
            conn.execute(f"ALTER TABLE tenants ADD COLUMN {column} {definition}")
    # Email receipt status (SMTP auto-send result). Manual WhatsApp
    # receipts need no queue/status. Legacy receipt_* columns in very
    # old databases are simply ignored.
    payment_columns = [row["name"] for row in conn.execute("PRAGMA table_info(payments)")]
    for column, definition in (
            ("email_status", "TEXT DEFAULT ''"),
            ("email_sent_at", "TEXT DEFAULT ''"),
            ("email_note", "TEXT DEFAULT ''"),
            ("sms_status", "TEXT DEFAULT ''"),
            ("sms_sent_at", "TEXT DEFAULT ''"),
            ("sms_note", "TEXT DEFAULT ''")):
        if column not in payment_columns:
            conn.execute(f"ALTER TABLE payments ADD COLUMN {column} {definition}")
    # Migration for optional automatic SMS settings. Only non-secret
    # values are stored; the provider API key stays in server env vars.
    for column, definition in (
            ("sms_provider", "TEXT DEFAULT 'smsgate_cloud'"),
            ("sms_sender_id", "TEXT DEFAULT ''"),
            ("sms_reminder_template_id", "TEXT DEFAULT ''"),
            ("sms_receipt_template_id", "TEXT DEFAULT ''"),
            ("sms_generic_url", "TEXT DEFAULT ''"),
            ("sms_auto_reminders", "INTEGER DEFAULT 1"),
            ("sms_auto_receipt", "INTEGER DEFAULT 1")):
        if column not in columns:
            conn.execute(f"ALTER TABLE accounts ADD COLUMN {column} {definition}")
    # Migration for sequential receipt numbers: each account/PG has its
    # own counter starting at 001 (accounts.next_receipt_number), and
    # every payment stores the number it was given
    # (payments.receipt_number). The counter only ever moves forward,
    # so a number is never reused after a payment is removed/undone.
    if "next_receipt_number" not in columns:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN "
            "next_receipt_number INTEGER NOT NULL DEFAULT 1")
    if "receipt_number" not in payment_columns:
        conn.execute(
            "ALTER TABLE payments ADD COLUMN receipt_number INTEGER")
    # Backfill payments recorded before receipt numbers existed, in
    # chronological order per account (demo receipts included), then
    # point each counter past the highest number ever used.
    for account in conn.execute(
            "SELECT id, next_receipt_number FROM accounts").fetchall():
        rows = conn.execute(
            """SELECT id, receipt_number FROM payments
               WHERE account_id = ?
               ORDER BY paid_on, created_at, id""",
            (account["id"],)).fetchall()
        highest = max([row["receipt_number"] or 0 for row in rows],
                      default=0)
        next_number = highest + 1
        for row in rows:
            if row["receipt_number"] is None:
                conn.execute(
                    "UPDATE payments SET receipt_number = ? WHERE id = ?",
                    (next_number, row["id"]))
                highest = next_number
                next_number += 1
        counter = max(account["next_receipt_number"] or 1, highest + 1)
        conn.execute(
            "UPDATE accounts SET next_receipt_number = ? WHERE id = ?",
            (counter, account["id"]))
    # Migration for the vacate-notice period setting (default 30 days):
    # a warning is shown when a tenant's vacating date is sooner than
    # this many days after the notice given date.
    if "notice_period_days" not in columns:
        conn.execute(
            "ALTER TABLE accounts ADD COLUMN "
            "notice_period_days INTEGER DEFAULT 30")
    # Migration for soft-removed rooms: removing an empty room hides it
    # but keeps removed tenants' payment history readable.
    room_columns = [row["name"] for row in conn.execute("PRAGMA table_info(rooms)")]
    if "active" not in room_columns:
        conn.execute("ALTER TABLE rooms ADD COLUMN active INTEGER NOT NULL DEFAULT 1")
    conn.commit()
    conn.close()
