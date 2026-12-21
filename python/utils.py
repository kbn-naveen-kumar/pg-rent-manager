"""Small helper functions: validation, months, reminders.

Kept separate from app.py so each rule is easy to test and explain.
"""
import re
import textwrap
from datetime import date, timedelta

from translations import month_name, normalise_language

SPECIAL_CHARACTERS = set("@#$%&*!?._-")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PHONE_PATTERN = re.compile(r"^[6-9]\d{9}$")


def normalise_phone(phone):
    """Return a 10-digit Indian mobile, or None if invalid.

    Accepts a pasted +91 / 91 prefix and spaces or hyphens, then requires
    exactly 10 digits starting with 6-9. Used for account identifiers and
    tenant phone / WhatsApp numbers so an 11+ digit number can never be
    saved by mistake.
    """
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    if PHONE_PATTERN.match(digits):
        return digits
    return None


def normalise_identifier(identifier):
    """Return a clean email/phone, or None if it is not valid.

    Owners can sign up with an email ID OR a 10-digit Indian mobile number.
    """
    value = (identifier or "").strip().lower()
    if "@" in value:
        value = value.replace(" ", "")
        return value if EMAIL_PATTERN.match(value) else None
    return normalise_phone(value)


def validate_password(password):
    """Password rule: minimum 6 characters + at least one special character."""
    if not password or len(password) < 6:
        return "Password must be at least 6 characters."
    if not any(char in SPECIAL_CHARACTERS for char in password):
        return "Password must include a special character like @ # $ % & *."
    return None


def current_month(today=None):
    today = today or date.today()
    return today.strftime("%Y-%m")


def parse_month(month):
    """'2026-12' -> (2026, 12). Falls back to the current month."""
    try:
        year, month_number = month.split("-")
        year, month_number = int(year), int(month_number)
        if 1 <= month_number <= 12:
            return year, month_number
    except (ValueError, AttributeError):
        pass
    today = date.today()
    return today.year, today.month


def shift_month(month, steps):
    year, month_number = parse_month(month)
    total = year * 12 + (month_number - 1) + steps
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def month_label(month, lang="en"):
    year, month_number = parse_month(month)
    return f"{month_name(lang, month_number)} {year}"


def due_date_for(month, due_day):
    year, month_number = parse_month(month)
    # February safety: never build an invalid date.
    day = min(max(int(due_day), 1), 28)
    return date(year, month_number, day)


def payment_status(rent, paid_amount, month, due_day, today=None):
    """Return paid / partial / pending / overdue for one tenant-month."""
    today = today or date.today()
    balance = rent - paid_amount
    if balance <= 0:
        return "paid"
    if paid_amount > 0:
        return "partial"
    if today > due_date_for(month, due_day):
        return "overdue"
    return "pending"


def reminder_kind(today, month, due_day):
    """Which reminder is due today? 1st, day-before-due, or overdue."""
    due = due_date_for(month, due_day)
    if today.day == 1:
        return "first"
    if (due - today).days == 1:
        return "day_before"
    if today > due:
        return "overdue"
    return None


def reminder_recipients(rows, kind):
    """Tenants who should get a reminder. Paid tenants are never included."""
    if kind is None:
        return []
    recipients = []
    for row in rows:
        if row["balance"] <= 0:
            continue  # already paid in full
        if kind == "overdue" and row["status"] not in ("overdue", "partial"):
            continue
        recipients.append(row)
    return recipients


REMINDER_TEXT = {
    "en": ('This is from "{pg}". This is a reminder that your rent '
           "for {month} is pending. "
           "Please pay as soon as possible. Thank you."),
    "hi": ('यह "{pg}" की ओर से है। यह याद दिलाया जाता है कि {month} '
           "का आपका किराया बाकी है। "
           "कृपया जल्द से जल्द भुगतान करें। धन्यवाद।"),
    "kn": ('ಇದು "{pg}" ನಿಂದ. {month} ತಿಂಗಳ ನಿಮ್ಮ ಬಾಡಿಗೆ ಬಾಕಿ ಇದೆ '
           "ಎಂದು ಜ್ಞಾಪಿಸಲಾಗುತ್ತಿದೆ. "
           "ದಯವಿಟ್ಟು ಆದಷ್ಟು ಬೇಗ ಪಾವತಿಸಿ. ಧನ್ಯವಾದಗಳು."),
    "te": ('ఇది "{pg}" నుండి. {month} నెల మీ అద్దె బాకీ ఉందని '
           "గుర్తు చేస్తున్నాము. "
           "దయచేసి వీలైనంత త్వరగా చెల్లించండి. ధన్యవాదాలు."),
    "ta": ('இது "{pg}" இலிருந்து. {month} மாதத்திற்கான உங்கள் வாடகை '
           "நிலுவையில் உள்ளது என்பதை நினைவூட்டுகிறோம். "
           "தயவுசெய்து விரைவில் செலுத்தவும். நன்றி."),
}

AMOUNT_PENDING_TEXT = {
    "en": " Amount pending: Rs {amount}. Due date: {due}.",
    "hi": " बाकी राशि: Rs {amount}। देय तिथि: {due}।",
    "kn": " ಬಾಕಿ ಮೊತ್ತ: Rs {amount}. ಗಡುವು ದಿನಾಂಕ: {due}.",
    "te": " బాకీ మొత్తం: Rs {amount}. గడువు తేదీ: {due}.",
    "ta": " நிலுவைத் தொகை: Rs {amount}. கடைசி தேதி: {due}.",
}

def reminder_message(row, pg_name, month, due_day, kind,
                     lang="en"):
    """Reminder text in Naveen's exact format, same for every reminder type
    (1st of month, day before due date, and overdue), in the owner's
    selected language. The exact month is shown, e.g. December 2026.
    Amount and due date come after the thank-you so the core
    message stays exactly as requested. PG name is never translated."""
    lang = normalise_language(lang)
    text = REMINDER_TEXT[lang].format(pg=pg_name,
                                      month=month_label(month, lang))
    due = due_date_for(month, due_day)
    due_text = f"{due.day:02d} {month_label(month, lang)}"
    text += AMOUNT_PENDING_TEXT[lang].format(
        amount=f"{row['balance']:,}", due=due_text)
    return text


def clean_phone(phone):
    """International digits (91 + 10-digit mobile), or '' if invalid.

    Returning '' for a bad number means no broken sms:/tel:/wa.me link is
    ever shown; the owner then sees the Copy message fallback instead.
    """
    digits = normalise_phone(phone)
    return "91" + digits if digits else ""




def whatsapp_number_for(row):
    """The tenant's WhatsApp number, or '' if they are not on WhatsApp.

    A separate WhatsApp number wins. Otherwise the phone number is used
    only when the owner ticked "Same WhatsApp number as phone number".
    """
    separate = clean_phone(row.get("whatsapp_phone"))
    if separate:
        return separate
    if row.get("phone_on_whatsapp", 1):
        return clean_phone(row.get("phone"))
    return ""


def whatsapp_link(phone, message):
    from urllib.parse import quote
    digits = clean_phone(phone)
    if not digits:
        return ""
    return f"https://wa.me/{digits}?text={quote(message, safe='')}"


def sms_link(phone, message):
    """sms: link with the reminder prefilled (works without WhatsApp)."""
    from urllib.parse import quote
    digits = clean_phone(phone)
    if not digits:
        return ""
    return f"sms:+{digits}?&body={quote(message, safe='')}"


def tel_link(phone):
    digits = clean_phone(phone)
    return f"tel:+{digits}" if digits else ""


def normalise_email(email):
    """Clean optional tenant email; return '' blank, None invalid."""
    value = (email or "").strip().lower().replace(" ", "")
    if not value:
        return ""
    return value if EMAIL_PATTERN.match(value) else None


def email_link(email, subject, message):
    """mailto: link with subject/body ready (manual fallback)."""
    from urllib.parse import quote
    clean = normalise_email(email)
    if not clean:
        return ""
    return (f"mailto:{clean}?subject={quote(subject, safe='')}"
            f"&body={quote(message, safe='')}")



RECEIPT_LABELS = {
    "en": ("Rent Receipt", "Receipt No", "Received from", "Rent for",
           "Amount paid", "Balance pending", "Date", "Method",
           "Reference", "Owner", "Thank you!"),
    "hi": ("किराया रसीद", "रसीद नंबर", "प्राप्त किया", "किराया महीना",
           "भुगतान राशि", "शेष राशि", "तारीख", "तरीका",
           "संदर्भ", "मालिक", "धन्यवाद!"),
    "kn": ("ಬಾಡಿಗೆ ರಶೀದಿ", "ರಶೀದಿ ಸಂಖ್ಯೆ", "ಸ್ವೀಕರಿಸಲಾಗಿದೆ", "ಬಾಡಿಗೆ ತಿಂಗಳು",
           "ಪಾವತಿಸಿದ ಮೊತ್ತ", "ಉಳಿದ ಮೊತ್ತ", "ದಿನಾಂಕ", "ವಿಧಾನ",
           "ಉಲ್ಲೇಖ", "ಮಾಲೀಕರು", "ಧನ್ಯವಾದಗಳು!"),
    "te": ("అద్దె రసీదు", "రసీదు నంబర్", "స్వీకరించినది", "అద్దె నెల",
           "చెల్లించిన మొత్తం", "మిగిలిన మొత్తం", "తేదీ", "విధానం",
           "సూచన", "యజమాని", "ధన్యవాదాలు!"),
    "ta": ("வாடகை ரசீது", "ரசீது எண்", "பெறப்பட்டது", "வாடகை மாதம்",
           "செலுத்திய தொகை", "மீதமுள்ள தொகை", "தேதி", "முறை",
           "குறிப்பு", "உரிமையாளர்", "நன்றி!"),
}


def format_receipt_number(receipt_number):
    """Receipt numbers start at 001 and grow: 001, 002, ..., 999, 1000."""
    return f"{int(receipt_number or 0):03d}"


def receipt_message(pg_name, owner_name, tenant_name, room_name, month,
                    amount, balance, paid_on, method, reference, receipt_no,
                    lang="en"):
    """Receipt text sent to the tenant after rent is marked paid, in the
    owner's selected language. Names/numbers are never translated."""
    (title, no, received, rent_for, paid_label, balance_label, date_label,
     method_label, reference_label, owner_label,
     thanks) = RECEIPT_LABELS[normalise_language(lang)]
    lines = [
        f"{pg_name} - {title}",
        f"{no}: {receipt_no}",
        f"{received}: {tenant_name} ({room_name})",
        f"{rent_for}: {month_label(month, lang)}",
        f"{paid_label}: Rs {amount:,}",
        f"{balance_label}: Rs {balance:,}",
        f"{date_label}: {paid_on}",
        f"{method_label}: {method}" + (f"  {reference_label}: {reference}"
                                       if reference else ""),
    ]
    if owner_name:
        lines.append(f"{owner_label}: {owner_name}")
    lines.append(thanks)
    return "\n".join(lines)


def safe_file_part(value, fallback="Tenant"):
    """Safe file/folder name part (keeps letters, numbers, spaces)."""
    cleaned = re.sub(r"[^\w .()\-]+", " ", str(value or ""), flags=re.UNICODE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .-")
    return cleaned or fallback


def receipt_pdf_filename(receipt_no, tenant_name, room_name):
    """Receipt PDF name, e.g. Receipt_003_-_Nnnnn_-_101.pdf."""
    def part(value, fallback):
        return safe_file_part(value, fallback).replace(" ", "_")
    return (f"Receipt_{part(receipt_no, '001')}_-_"
            f"{part(tenant_name, 'Tenant')}_-_"
            f"{part(room_name, 'Room')}.pdf")


def _pdf_escape(text):
    return (str(text).replace("\\", "\\\\")
            .replace("(", "\\(").replace(")", "\\)"))


def make_text_pdf(title, lines):
    """Build a small, valid one-page PDF using only the standard library.

    Uses the built-in Helvetica font, so no PDF dependency is needed.
    Text is encoded as WinAnsi; characters outside that set are shown
    as '?' rather than corrupting the file.
    """
    wrapped = []
    for line in lines:
        parts = textwrap.wrap(str(line), width=82) or [""]
        wrapped.extend(parts)
    commands = ["BT", "/F1 18 Tf", "56 786 Td",
                f"({_pdf_escape(title)}) Tj", "ET",
                "BT", "/F1 12 Tf", "56 748 Td", "17 TL"]
    for index, line in enumerate(wrapped[:38]):
        if index:
            commands.append("T*")
        commands.append(f"({_pdf_escape(line)}) Tj")
    commands.append("ET")
    stream = "\n".join(commands).encode("cp1252", "replace")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
         b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
        b"/Encoding /WinAnsiEncoding >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
        + stream + b"\nendstream",
        (b"<< /Title (" + _pdf_escape(title).encode("cp1252", "replace")
         + b") /Creator (PG Rent Manager) >>"),
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode())
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R /Info 6 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n".encode())
    return bytes(output)


# ---------- beds / rooms availability ----------
def availability_rows(rooms):
    """Normalise room rows with occupied/vacant bed counts.

    Availability is always calculated live from active tenants, so it
    updates automatically when a tenant is added, removed (vacated),
    moved, or added back - there is no separate counter to go stale.
    """
    rows = []
    for room in rooms:
        row = dict(room)
        capacity = max(int(row.get("capacity") or 0), 0)
        occupied = min(max(int(row.get("occupied") or 0), 0), capacity)
        row["capacity"] = capacity
        row["occupied"] = occupied
        row["vacant"] = capacity - occupied
        row["sharing"] = capacity
        row["is_available"] = row["vacant"] > 0
        # Beds with an active vacate notice are still occupied today;
        # they only become vacant from the day after vacating_date.
        row.setdefault("upcoming_vacates", [])
        row["upcoming_vacating_beds"] = len(row["upcoming_vacates"])
        row["next_bed_available_from"] = (
            row["upcoming_vacates"][0]["bed_available_from"]
            if row["upcoming_vacates"] else "")
        row["has_upcoming_bed"] = bool(row["upcoming_vacates"])
        rows.append(row)
    return rows


def availability_summary(rooms):
    """Total / occupied / vacant beds and rooms with a vacant bed."""
    rows = availability_rows(rooms)
    return {
        "rooms": rows,
        "total_beds": sum(r["capacity"] for r in rows),
        "occupied_beds": sum(r["occupied"] for r in rows),
        "vacant_beds": sum(r["vacant"] for r in rows),
        "rooms_available": sum(1 for r in rows if r["is_available"]),
        "upcoming_vacating_beds": sum(
            r["upcoming_vacating_beds"] for r in rows),
        "total_rooms": len(rows),
    }


# ---------- vacate notice / deposit refund ----------
def bed_available_from(vacating_date):
    """First day a vacating tenant's bed is empty.

    The tenant still occupies the bed through the vacating date, so
    vacating on 20 December means the bed is available from
    21 December, not on 20 December. Accepts a date or ISO string and
    returns a date (or None for an invalid/missing value).
    """
    if isinstance(vacating_date, str):
        try:
            vacating_date = date.fromisoformat(vacating_date.strip())
        except ValueError:
            return None
    if not isinstance(vacating_date, date):
        return None
    return vacating_date + timedelta(days=1)


def deposit_refund(deposit, pending_rent, deductions):
    """Deposit refund to tenant = deposit - pending rent - maintenance charge.

    Can be negative: that means the tenant still owes the owner money
    even after the full deposit is adjusted.
    """
    return int(deposit or 0) - int(pending_rent or 0) - int(deductions or 0)


VACATE_TEXT = {
    "en": ('This is from "{pg}". Your vacate notice is confirmed. '
           "Vacating date: {date}. Deposit refund amount: Rs {refund} "
           "(deposit Rs {deposit} - pending rent Rs {pending} - "
           "maintenance charge Rs {deductions}). Thank you."),
    "hi": ('यह "{pg}" की ओर से है। आपका खाली करने का नोटिस पक्का हो गया है। '
           "खाली करने की तारीख: {date}। जमा वापसी राशि: Rs {refund} "
           "(जमा Rs {deposit} - बाकी किराया Rs {pending} - "
           "रखरखाव शुल्क Rs {deductions})। धन्यवाद।"),
    "kn": ('ಇದು "{pg}" ನಿಂದ. ನಿಮ್ಮ ಖಾಲಿ ಮಾಡುವ ನೋಟಿಸ್ ಖಚಿತವಾಗಿದೆ. '
           "ಖಾಲಿ ಮಾಡುವ ದಿನಾಂಕ: {date}. ಠೇವಣಿ ಮರುಪಾವತಿ ಮೊತ್ತ: Rs {refund} "
           "(ಠೇವಣಿ Rs {deposit} - ಬಾಕಿ ಬಾಡಿಗೆ Rs {pending} - "
           "ನಿರ್ವಹಣಾ ಶುಲ್ಕ Rs {deductions}). ಧನ್ಯವಾದಗಳು."),
    "te": ('ఇది "{pg}" నుండి. మీ ఖాళీ నోటీసు ఖరారైంది. '
           "ఖాళీ చేసే తేదీ: {date}. డిపాజిట్ వాపసు మొత్తం: Rs {refund} "
           "(డిపాజిట్ Rs {deposit} - బాకీ అద్దె Rs {pending} - "
           "నిర్వహణ ఛార్జీ Rs {deductions}). ధన్యవాదాలు."),
    "ta": ('இது "{pg}" இலிருந்து. உங்கள் காலி செய்யும் அறிவிப்பு உறுதி செய்யப்பட்டது. '
           "காலி செய்யும் தேதி: {date}. வைப்புத்தொகை திரும்பும் தொகை: Rs {refund} "
           "(வைப்புத்தொகை Rs {deposit} - நிலுவை வாடகை Rs {pending} - "
           "பராமரிப்புக் கட்டணம் Rs {deductions}). நன்றி."),
}


def vacate_message(pg_name, vacating_date, deposit, pending_rent,
                   deductions, refund, lang="en"):
    """WhatsApp confirmation to the tenant: vacate date + refund amount,
    with the deposit calculation shown. Names/numbers never translated."""
    return VACATE_TEXT[normalise_language(lang)].format(
        pg=pg_name, date=vacating_date,
        refund=f"{int(refund or 0):,}", deposit=f"{int(deposit or 0):,}",
        pending=f"{int(pending_rent or 0):,}",
        deductions=f"{int(deductions or 0):,}")
