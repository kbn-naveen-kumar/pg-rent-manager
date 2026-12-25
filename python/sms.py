"""Automatic SMS sending for PG Rent Manager (optional, paid).

Manual WhatsApp stays the free default. Automatic SMS is an owner-paid
option through a third-party provider account the owner creates
themselves (Fast2SMS, MSG91, or a generic HTTPS JSON API).

Security rules:
- The provider API key is read ONLY from server environment variables
  (SMS_API_KEY, or FAST2SMS_API_KEY / MSG91_AUTH_KEY). It is never
  stored in the database, never shown on any page, and never accepted
  through a web form.
- India commercial SMS needs DLT registration: a registered sender ID
  (header) and registered message templates. Those non-secret IDs are
  saved in Settings per PG account.
- Nothing is sent unless the owner selected a provider, the server key
  is present, and the owner turned the option on / tapped a send button.

A "transport" callable (url, headers, payload_dict) -> (status, body)
can be injected for tests so no real SMS is ever sent in tests.
"""
import base64
import json
import os
import urllib.error
import urllib.request

from utils import normalise_phone

PROVIDERS = ("off", "smsgate_cloud", "smsgate_local", "textbee",
             "fast2sms_quick", "fast2sms", "msg91", "generic")

PROVIDER_LABELS = {
    "off": "Off (WhatsApp manual only - free)",
    "smsgate_cloud": "SMSGate Cloud - FREE, your Android phone + SIM",
    "smsgate_local": "SMSGate Local - FREE, your Android phone + SIM",
    "textbee": "textbee - FREE 300/month, your Android phone + SIM",
    "fast2sms_quick": "Fast2SMS Quick (no DLT, random sender)",
    "fast2sms": "Fast2SMS DLT (own sender ID)",
    "msg91": "MSG91",
    "generic": "Generic HTTPS API",
}

# Environment variable that holds the key for each provider. SMS_API_KEY
# works for every provider; the provider-specific name wins if both set.
KEY_ENV_VARS = {
    "textbee": ("TEXTBEE_API_KEY", "SMS_API_KEY"),
    "fast2sms_quick": ("FAST2SMS_API_KEY", "SMS_API_KEY"),
    "fast2sms": ("FAST2SMS_API_KEY", "SMS_API_KEY"),
    "msg91": ("MSG91_AUTH_KEY", "SMS_API_KEY"),
    "generic": ("SMS_API_KEY",),
}

FAST2SMS_URL = "https://www.fast2sms.com/dev/bulkV2"
SMSGATE_CLOUD_URL = "https://api.sms-gate.app/3rdparty/v1/messages"
TEXTBEE_URL = "https://api.textbee.dev/api/v1/gateway/send-sms"
MSG91_URL = "https://control.msg91.com/api/v5/flow/"


def api_key_for(provider):
    """Server-side key for a provider, or '' if not configured."""
    for name in KEY_ENV_VARS.get(provider, ()):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def key_env_hint(provider):
    names = KEY_ENV_VARS.get(provider, ("SMS_API_KEY",))
    return " or ".join(names)


def default_transport(url, headers, payload):
    """Real HTTPS POST of JSON. Returns (http_status, body_text)."""
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={**headers, "Content-Type": "application/json",
                 "Accept": "application/json",
                 "User-Agent": "PG-Rent-Manager/1.0"},
        method="POST")
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode(
                "utf-8", "replace")[:2000]
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode("utf-8", "replace")[:2000]
    except Exception as error:  # network/DNS/timeout
        raise RuntimeError(f"SMS provider could not be reached: {error}")


def build_request(provider, settings, phone, message, variables):
    """(url, headers, payload) for one SMS. Raises ValueError if the
    saved settings are incomplete for that provider.

    ``variables`` fills the DLT template placeholders in order:
    reminder = PG name, month, amount pending, due date;
    receipt  = PG name, receipt no, amount paid, balance, month.
    """
    if provider in ("smsgate_cloud", "smsgate_local"):
        username = os.environ.get("SMSGATE_USERNAME", "").strip()
        password = os.environ.get("SMSGATE_PASSWORD", "").strip()
        if not username or not password:
            raise ValueError(
                "SMSGate username/password are not set on the server. "
                "Set SMSGATE_USERNAME and SMSGATE_PASSWORD in the "
                "hosting environment settings and restart. Never "
                "paste them in the website.")
        if provider == "smsgate_cloud":
            url = SMSGATE_CLOUD_URL
        else:
            url = (settings.get("sms_generic_url") or "").strip()
            if not url:
                raise ValueError(
                    "Add your Android phone local gateway URL in "
                    "Settings, for example http://192.168.1.50:8080/message")
            if not (url.startswith("http://") or url.startswith("https://")):
                raise ValueError("Gateway URL must start with http:// or https://")
        basic = base64.b64encode(
            f"{username}:{password}".encode()).decode()
        payload = {"phoneNumbers": ["+91" + phone],
                   "textMessage": {"text": message}, "ttl": 3600}
        return url, {"Authorization": f"Basic {basic}"}, payload

    key = api_key_for(provider)
    if not key:
        raise ValueError(
            f"SMS API key is not set on the server. Set "
            f"{key_env_hint(provider)} in the hosting environment "
            f"settings and restart. Never paste the key in the website.")
    sender_id = (settings.get("sms_sender_id") or "").strip()
    template_id = (settings.get("template_id") or "").strip()

    if provider == "textbee":
        return TEXTBEE_URL, {"x-api-key": key}, {
            "recipients": ["+91" + phone], "message": message}

    if provider in ("fast2sms", "fast2sms_quick"):
        if provider == "fast2sms" and template_id:
            # DLT route: message = registered template ID, values fill
            # the {#var#} placeholders in order.
            if not sender_id:
                raise ValueError(
                    "Add your DLT sender ID in Settings before sending.")
            payload = {
                "route": "dlt",
                "sender_id": sender_id,
                "message": template_id,
                "variables_values": "|".join(str(v) for v in variables),
                "numbers": phone,
            }
        elif provider == "fast2sms":
            raise ValueError(
                "Add your DLT template ID in Settings, or choose "
                "Fast2SMS Quick (no DLT) instead.")
        else:
            # Quick route (route=q): free text, no DLT, random sender.
            # Fast2SMS gives Rs 50 signup credit (~200 SMS at Rs 0.25),
            # but Quick API unlock needs Rs 100 total recharge and
            # Quick API Access switched on in their panel.
            payload = {"route": "q", "message": message,
                       "language": "english", "flash": 0,
                       "numbers": phone}
        return FAST2SMS_URL, {"authorization": key}, payload

    if provider == "msg91":
        if not template_id:
            raise ValueError(
                "MSG91 needs your DLT template ID in Settings before "
                "sending.")
        recipient = {"mobiles": "91" + phone}
        for index, value in enumerate(variables, start=1):
            recipient[f"var{index}"] = str(value)
        payload = {"template_id": template_id, "short_url": "0",
                   "recipients": [recipient]}
        return MSG91_URL, {"authkey": key}, payload

    if provider == "generic":
        url = (settings.get("sms_generic_url") or "").strip()
        if not url.lower().startswith("https://"):
            raise ValueError(
                "Add your SMS provider HTTPS API URL in Settings "
                "before sending.")
        payload = {
            "to": "91" + phone,
            "phone": phone,
            "message": message,
            "sender_id": sender_id,
            "template_id": template_id,
            "variables": [str(v) for v in variables],
        }
        return url, {"Authorization": f"Bearer {key}"}, payload

    raise ValueError("Automatic SMS is off in Settings.")


def send_sms(settings, phone, message, variables=(), transport=None):
    """Send one SMS. Returns a short provider note on success.

    Raises ValueError for incomplete settings / bad number and
    RuntimeError when the provider rejects or cannot be reached.
    The API key is never included in any message or return value.
    """
    provider = (settings.get("sms_provider") or "off").strip().lower()
    if provider not in PROVIDERS or provider == "off":
        raise ValueError("Automatic SMS is off in Settings.")
    number = normalise_phone(phone)
    if not number:
        raise ValueError("No valid 10-digit mobile number for this SMS.")
    url, headers, payload = build_request(
        provider, settings, number, message, list(variables))
    transport = transport or default_transport
    status, body = transport(url, headers, payload)
    if status >= 400:
        raise RuntimeError(
            f"SMS provider rejected the message (HTTP {status}). "
            f"Check balance, DLT sender ID and template ID.")
    # Some providers return HTTP 200 with an error body.
    lowered = (body or "").lower()
    if '"return":false' in lowered.replace(" ", "") or \
            '"type":"error"' in lowered.replace(" ", ""):
        raise RuntimeError(
            "SMS provider rejected the message. Check balance, DLT "
            "sender ID and template ID.")
    return f"SMS sent via {PROVIDER_LABELS[provider]} to {number}."


def sms_status(settings):
    """Safe status for the Settings page; never exposes the key."""
    provider = (settings.get("sms_provider") or "off").strip().lower()
    if provider not in PROVIDERS:
        provider = "off"
    if provider in ("smsgate_cloud", "smsgate_local"):
        key_set = bool(os.environ.get("SMSGATE_USERNAME", "").strip()
                       and os.environ.get("SMSGATE_PASSWORD", "").strip())
    elif provider != "off":
        key_set = bool(api_key_for(provider))
    else:
        key_set = False
    missing = []
    if provider != "off":
        if not key_set:
            if provider in ("smsgate_cloud", "smsgate_local"):
                missing.append("SMSGATE_USERNAME + SMSGATE_PASSWORD on the server")
            else:
                missing.append(key_env_hint(provider) + " on the server")
        if provider == "smsgate_local" and not (
                settings.get("sms_generic_url") or "").strip():
            missing.append("Android phone local gateway URL")
        if provider in ("fast2sms", "generic") and not (
                settings.get("sms_sender_id") or "").strip():
            missing.append("DLT sender ID")
        if provider == "msg91" and not (
                settings.get("sms_reminder_template_id") or "").strip():
            missing.append("reminder template ID")
        if provider == "generic" and not (
                settings.get("sms_generic_url") or "").strip():
            missing.append("provider HTTPS API URL")
    return {
        "provider": provider,
        "provider_label": PROVIDER_LABELS[provider],
        "key_set": key_set,
        "configured": provider != "off" and not missing,
        "missing": missing,
    }
