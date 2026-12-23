"""Pure helpers shared across services/handlers (no I/O, no network)."""

import base64
import binascii
import random
import re
import string


def bytes_to_gb(bytes_value):
    return round(bytes_value / (1000 ** 3), 2)


def clean_ss_url(url_str):
    if not url_str:
        return ""
    main_part = url_str.replace("ss://", "").split("#")[0].split("?")[0]
    return main_part.strip()


def generate_random_redeem_code():
    chars = string.ascii_lowercase + string.digits
    return ''.join(random.choices(chars, k=10))


def extract_chat_id_from_key_name(key_name):
    if not key_name:
        return None
    match = re.search(r'\((\d{8,12})\)', key_name)
    if match:
        return match.group(1)
    return None


# Telegram-network helper lives here (single source of truth) so handlers
# and tests import one canonical implementation.
def is_user_subscribed(user_id):
    """Check force-join channel membership.

    Admins bypass the check. Unknown API errors fail-open (old behaviour:
    bot stays usable when Telegram API hiccups). ``restricted`` members
    (invite-link joins) count as subscribed so legit users are not locked
    out -- this was a Phase-1 TODO, now fixed. An empty/missing
    ``REQUIRED_CHANNEL`` disables the check entirely (local dev bots).
    """
    from bot_app.config import REQUIRED_CHANNEL, is_admin
    from bot_app.extensions import bot

    if not REQUIRED_CHANNEL:
        return True
    if is_admin(user_id):
        return True
    try:
        member = bot.get_chat_member(REQUIRED_CHANNEL, user_id)
        if member.status in ('creator', 'administrator', 'member', 'restricted'):
            return True
    except Exception as e:
        print("Force Join Check Error:", e)
        return True
    return False



# --- ss:// parsing (shared: routes_app, orders cleanup, key cleanup) ---
def _b64url_decode(raw: str):
    """Base64url-decode with missing padding tolerated; None on failure."""
    try:
        padded = raw + "=" * (-len(raw) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


def parse_ss_key(access_key: str):
    """Parse an Outline ``ss://`` access key.

    Accepts every form the Outline client produces::

        ss://<base64(method:password@host:port)>[#tag]
        ss://<base64(method:password)>@host:port[#tag]
        ss://method:password@host:port[#tag]

    Returns ``{"method", "password", "host", "port", "tag"}`` or ``None``
    when the key is not a recognisable ``ss://`` URL. The password is
    returned only so the caller can match it against the registry — it is
    never written to a response.
    """
    if not access_key or not isinstance(access_key, str):
        return None
    raw = access_key.strip()
    if not raw.startswith("ss://"):
        return None
    rest = raw[len("ss://"):]
    tag = ""
    if "#" in rest:
        rest, tag = rest.split("#", 1)
    if "?" in rest:
        rest = rest.split("?", 1)[0]
    if not rest:
        return None

    userinfo = None
    hostport = None
    if "@" in rest:
        userinfo, hostport = rest.rsplit("@", 1)
    else:
        decoded = _b64url_decode(rest)
        if decoded is None or "@" not in decoded:
            return None
        userinfo, hostport = decoded.rsplit("@", 1)

    if userinfo is None or hostport is None:
        return None
    if ":" in userinfo:
        method, password = userinfo.split(":", 1)
    else:
        decoded = _b64url_decode(userinfo)
        if decoded is None or ":" not in decoded:
            return None
        method, password = decoded.split(":", 1)
    if not password:
        return None

    host = hostport.strip()
    port = None
    if host.startswith("[") and "]" in host:  # [ipv6]:port
        host, _, tail = host[1:].partition("]")
        tail = tail.lstrip(":")
        port = int(tail) if tail.isdigit() else None
    elif ":" in host:
        host, _, tail = host.rpartition(":")
        port = int(tail) if tail.isdigit() else None
    host = host.strip().lower()
    if not host:
        return None
    return {
        "method": method or "",
        "password": password,
        "host": host,
        "port": port,
        "tag": tag,
    }
