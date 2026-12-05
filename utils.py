import html
import random
import re
import string
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, Optional, Set, Tuple

from aiogram import Bot
from aiogram.enums import ChatMemberStatus
from config import IST, LOG_CHANNEL_ID, SUPER_ADMIN_IDS

# Admin cache: {chat_id: (timestamp, admin_ids_set, owner_ids_set)}
_ADMIN_CACHE: Dict[int, Tuple[float, Set[int], Set[int]]] = {}
CACHE_TTL_SECONDS = 60


def generate_trade_id() -> str:
    chars = string.ascii_uppercase + string.digits
    return "TID" + "".join(random.choices(chars, k=6))


def ist_now_str() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")


def ist_date_str() -> str:
    return datetime.now(IST).strftime("%d %b %Y")


def esc(text: Optional[str]) -> str:
    return html.escape(str(text)) if text else "N/A"


def build_msg_link(chat_id: int, message_id: int) -> str:
    str_id = str(chat_id)
    if str_id.startswith("-100"):
        internal_id = str_id[4:]
        return f"https://t.me/c/{internal_id}/{message_id}"
    return ""


async def get_chat_roles(bot: Bot, chat_id: int) -> Tuple[Set[int], Set[int]]:
    """Returns (all_admin_ids, super_admin_ids) with 60s caching."""
    now = time.time()
    cached = _ADMIN_CACHE.get(chat_id)
    if cached and (now - cached[0]) < CACHE_TTL_SECONDS:
        return cached[1], cached[2]

    admins = await bot.get_chat_administrators(chat_id)
    admin_ids = set(SUPER_ADMIN_IDS)
    super_ids = set(SUPER_ADMIN_IDS)

    for member in admins:
        uid = member.user.id
        admin_ids.add(uid)
        if member.status == ChatMemberStatus.CREATOR:
            super_ids.add(uid)

    _ADMIN_CACHE[chat_id] = (now, admin_ids, super_ids)
    return admin_ids, super_ids


def parse_deal_form(text: str) -> Optional[dict]:
    """Detects and parses the group's deal form."""
    if not text:
        return None

    upper = text.upper()
    if not ("DEAL AMOUNT" in upper and "BUYER" in upper and "SELLER" in upper):
        return None

    def extract(pattern: str) -> str:
        match = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        return match.group(1).strip() if match else ""

    deal_info = extract(r"DEAL\s*INFO\s*[:\-]\s*(.+)")
    buyer_raw = extract(r"BUYER\s*[:\-]\s*(.+)")
    seller_raw = extract(r"SELLER\s*[:\-]\s*(.+)")
    amount_raw = extract(r"DEAL\s*AMOUNT\s*[:\-]\s*(.+)")
    pay_method = extract(r"PAYMENT\s*METHOD\s*[:\-]\s*(.+)")
    pay_source = extract(r"PAYMENT\s*SOURCE\s*[:\-]\s*(.+)")

    # Extract @usernames
    buyer_match = re.search(r"@([A-Za-z0-9_]{4,32})", buyer_raw)
    seller_match = re.search(r"@([A-Za-z0-9_]{4,32})", seller_raw)
    buyer_user = f"@{buyer_match.group(1)}" if buyer_match else buyer_raw
    seller_user = f"@{seller_match.group(1)}" if seller_match else seller_raw

    # Detect currency
    combined_curr = f"{amount_raw} {pay_method} {pay_source}".upper()
    if any(tok in combined_curr for tok in ["USDT", "$", "USD", "CRYPTO", "BINANCE", "TRC20", "BEP20"]):
        currency = "USDT"
    else:
        currency = "INR"

    # Parse numeric amount
    num_match = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)", amount_raw)
    amount = None
    if num_match:
        try:
            amount = Decimal(num_match.group(1).replace(",", ""))
        except InvalidOperation:
            amount = None

    if amount is None or amount <= 0:
        return None

    payment_display = pay_method or pay_source or ("USDT Wallet" if currency == "USDT" else "UPI / Bank")
    if pay_method and pay_source and "(BANK" not in pay_source.upper():
        payment_display = f"{pay_method} ({pay_source})"

    return {
        "deal_info": deal_info or "Not specified",
        "buyer": buyer_user or "Unknown",
        "seller": seller_user or "Unknown",
        "amount": amount,
        "currency": currency,
        "payment_method": payment_display,
    }


def parse_amount_and_currency(args_text: str, default_currency: str) -> Tuple[Optional[Decimal], str]:
    """Parses optional override like '/add 1500' or '/add 100 usdt'."""
    if not args_text:
        return None, default_currency

    upper = args_text.upper()
    currency = "USDT" if any(k in upper for k in ["USDT", "$", "USD"]) else (
        "INR" if any(k in upper for k in ["INR", "₹", "RS"]) else default_currency
    )
    match = re.search(r"(\d+(?:,\d+)*(?:\.\d+)?)", args_text)
    if not match:
        return None, currency
    try:
        return Decimal(match.group(1).replace(",", "")), currency
    except InvalidOperation:
        return None, currency


async def send_log(bot: Bot, text: str):
    """Fail-safe logger to private audit channel."""
    if not LOG_CHANNEL_ID:
        return
    try:
        await bot.send_message(
            chat_id=LOG_CHANNEL_ID,
            text=text,
            disable_web_page_preview=True,
        )
    except Exception as e:
        print(f"[LOG CHANNEL ERROR] {e}")
