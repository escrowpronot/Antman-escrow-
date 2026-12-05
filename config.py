import os
from decimal import Decimal, ROUND_HALF_UP
from dotenv import load_dotenv
import pytz

load_dotenv()

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
DATABASE_URL = os.getenv("DATABASE_URL", "")
ALLOWED_GROUP_ID = int(os.getenv("ALLOWED_GROUP_ID", "0"))
LOG_CHANNEL_ID = int(os.getenv("LOG_CHANNEL_ID", "0"))
PORT = int(os.getenv("PORT", "8080"))

IST = pytz.timezone("Asia/Kolkata")

# Hardcoded Super Admin (@AbyssVortex) + Group Owner (auto-detected via Telegram API)
SUPER_ADMIN_IDS = {8325196902}

VOUCH_HANDLE = "@ANTMANESCROW"

FEES_TEXT = """<b>𝐄𝐒𝐂𝐑𝐎𝐖 𝐂𝐇𝐀𝐑𝐆𝐄𝐒</b>

💸 ₹0 - ₹100 ➜ ₹10
💸 ₹101 - ₹300 ➜ ₹15
💸 ₹301 - ₹500 ➜ ₹20
💸 ₹501 - ₹1,000 ➜ ₹30
💸 ₹1,001 - ₹2,000 ➜ ₹50
💸 ₹2,001 - ₹5,000 ➜ 3.5%
💸 Above ₹5,000 ➜ 3%

💸 USDT DEALS ➜ 2% ONLY

⚠️ <b>𝐓𝐄𝐑𝐌𝐒 &amp; 𝐂𝐎𝐍𝐃𝐈𝐓𝐈𝐎𝐍𝐒</b>

🚫 If a deal is cancelled after the escrow process has started, the escrow fee remains payable and is non-refundable.

𝐎𝐍𝐋𝐘 𝐃𝐄𝐀𝐋 𝐕𝐈𝐀 𝐄𝐒𝐂𝐑𝐎𝐖 🍁
✨ 𝐒𝐚𝐟𝐞 • 𝐓𝐫𝐮𝐬𝐭𝐞𝐝 • 𝐒𝐞𝐜𝐮𝐫𝐞 ✨"""

FORM_TEXT = """<code>DEAL INFO :

BUYER : 

SELLER : 

DEAL AMOUNT : 

TIME TO COMPLETE DEAL : 

PAYMENT METHOD :

PAYMENT SOURCE :
(BANK Or $ WALLET)

MM PREFERRED :</code>"""


def calculate_fee(amount: Decimal, currency: str) -> Decimal:
    """Calculate escrow fee based on INR slabs or flat 2% USDT."""
    if currency.upper() == "USDT":
        fee = amount * Decimal("0.02")
    else:
        if amount <= Decimal("100"):
            fee = Decimal("10")
        elif amount <= Decimal("300"):
            fee = Decimal("15")
        elif amount <= Decimal("500"):
            fee = Decimal("20")
        elif amount <= Decimal("1000"):
            fee = Decimal("30")
        elif amount <= Decimal("2000"):
            fee = Decimal("50")
        elif amount <= Decimal("5000"):
            fee = amount * Decimal("0.035")
        else:
            fee = amount * Decimal("0.03")

    return fee.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def format_money(amount: Decimal, currency: str) -> str:
    """Format INR or USDT cleanly."""
    amt = Decimal(amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if currency.upper() == "USDT":
        return f"{amt:,.2f} USDT"
    return f"₹{amt:,.2f}"
      
