import asyncio
import logging
import re
from decimal import Decimal, InvalidOperation

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command
from aiogram.types import Message
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import (
    ALLOWED_GROUP_ID,
    BOT_TOKEN,
    DATABASE_URL,
    FEES_TEXT,
    FORM_TEXT,
    IST,
    PORT,
    VOUCH_HANDLE,
    calculate_fee,
    format_money,
)
from database import Database
from utils import (
    build_msg_link,
    esc,
    generate_trade_id,
    get_chat_roles,
    ist_date_str,
    ist_now_str,
    parse_amount_and_currency,
    parse_deal_form,
    send_log,
)

logging.basicConfig(level=logging.INFO)
db = Database()
router = Router()


def is_allowed_group(message: Message) -> bool:
    if message.chat.type not in (ChatType.GROUP, ChatType.SUPERGROUP):
        return False
    if ALLOWED_GROUP_ID and message.chat.id != ALLOWED_GROUP_ID:
        return False
    return True


async def check_admin(bot: Bot, message: Message) -> tuple[bool, bool]:
    """Returns (is_admin, is_super_admin). Silently False for non-admins."""
    if not message.from_user or not is_allowed_group(message):
        return False, False
    admin_ids, super_ids = await get_chat_roles(bot, message.chat.id)
    uid = message.from_user.id
    return (uid in admin_ids), (uid in super_ids)


async def resolve_target_deal(message: Message, arg_text: str):
    """Finds deal by Trade ID argument OR by replying to Deal Started card."""
    if arg_text:
        token = arg_text.split()[0]
        return await db.get_deal_by_trade_id(token)
    if message.reply_to_message:
        return await db.get_deal_by_card_msg(message.reply_to_message.message_id)
    return None


def format_user_tag(username: str, user_id: int | None) -> str:
    uid_str = f" <code>[{user_id}]</code>" if user_id else ""
    return f"{esc(username)}{uid_str}"


def format_admin_handle(user) -> str:
    return f"@{user.username}" if user.username else esc(user.full_name)


# --- 1. COMMANDS: /form & /fees ---

@router.message(Command("form"))
async def cmd_form(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return
    await message.reply(FORM_TEXT)


@router.message(Command("fees"))
async def cmd_fees(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return
    await message.reply(FEES_TEXT)


# --- 2. COMMAND: /add (Reply to Deal Form) ---

@router.message(Command("add"))
async def cmd_add(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return

    if not message.reply_to_message or not message.reply_to_message.text:
        await message.reply("⚠️ Deal form par reply karke <code>/add</code> chalao.")
        return

    form_msg = message.reply_to_message
    existing = await db.get_deal_by_form_msg(form_msg.message_id)
    if existing:
        await message.reply(
            f"⚠️ Is form par deal pehle hi open hai: <b>#{existing['trade_id']}</b>"
        )
        return

    parsed = parse_deal_form(form_msg.text)
    if not parsed:
        await message.reply("⚠️ Valid deal form detect nahi hua. Form fields check karo.")
        return

    # Optional amount/currency/fee override: /add 1500, /add fee=0, /add 50 usdt fee=1
    parts = message.text.split(maxsplit=1)
    args = parts[1] if len(parts) > 1 else ""

    custom_fee = None
    fee_match = re.search(r"\bfee\s*=\s*(\d+(?:\.\d+)?)\b", args, re.IGNORECASE)
    if fee_match:
        custom_fee = Decimal(fee_match.group(1)).quantize(Decimal("0.01"))
        args = re.sub(r"\bfee\s*=\s*\d+(?:\.\d+)?\b", "", args, flags=re.IGNORECASE)
        args = re.sub(r"\s+", " ", args).strip()

    override_amt, currency = parse_amount_and_currency(args, parsed["currency"])
    deal_amount = override_amt if override_amt else parsed["amount"]

    if custom_fee is not None:
        fee_amount = custom_fee
    else:
        fee_amount = calculate_fee(deal_amount, currency)
    total_received = deal_amount + fee_amount

    # Resolve permanent numeric IDs from cache
    buyer_id = await db.get_user_id_by_username(parsed["buyer"])
    seller_id = await db.get_user_id_by_username(parsed["seller"])

    # If the person who sent the form is Buyer or Seller, capture their ID directly
    if form_msg.from_user and form_msg.from_user.username:
        sender_u = f"@{form_msg.from_user.username}".lower()
        if sender_u == parsed["buyer"].lower():
            buyer_id = form_msg.from_user.id
        elif sender_u == parsed["seller"].lower():
            seller_id = form_msg.from_user.id

    trade_id = generate_trade_id()
    admin = message.from_user
    await db.upsert_user(admin.id, admin.username, admin.full_name)

    card_text = (
        f"🟢 <b>Deal Started</b>\n"
        f"💰 <b>Deal Amount:</b> {format_money(deal_amount, currency)}\n"
        f"🧾 <b>Escrow Fee:</b> {format_money(fee_amount, currency)}\n"
        f"📥 <b>Total Received:</b> {format_money(total_received, currency)}\n"
        f"🆔 <b>Trade ID:</b> #{trade_id}\n\n"
        f"📌 <b>Deal Info:</b> {esc(parsed['deal_info'])}\n"
        f"💳 <b>Payment:</b> {esc(parsed['payment_method'])}\n"
        f"👤 <b>Buyer:</b> {format_user_tag(parsed['buyer'], buyer_id)}\n"
        f"👤 <b>Seller:</b> {format_user_tag(parsed['seller'], seller_id)}\n\n"
        f"🛡️ <b>Escrowed By:</b> {format_admin_handle(admin)}"
    )

    sent_card = await form_msg.reply(card_text)

    await db.create_deal({
        "trade_id": trade_id,
        "chat_id": message.chat.id,
        "form_message_id": form_msg.message_id,
        "deal_card_msg_id": sent_card.message_id,
        "deal_info": parsed["deal_info"],
        "payment_method": parsed["payment_method"],
        "buyer_username": parsed["buyer"],
        "buyer_id": buyer_id,
        "seller_username": parsed["seller"],
        "seller_id": seller_id,
        "admin_id": admin.id,
        "admin_username": admin.username,
        "admin_name": admin.full_name,
        "currency": currency,
        "deal_amount": deal_amount,
        "fee_amount": fee_amount,
        "total_received": total_received,
    })

    # Private Log
    link = build_msg_link(message.chat.id, sent_card.message_id)
    link_line = f'\n🔗 <a href="{link}">Jump to Group Message</a>' if link else ""
    await send_log(
        bot,
        f"🗂 <b>LOG: DEAL OPENED</b>\n"
        f"🆔 Trade ID: <code>#{trade_id}</code>\n"
        f"💰 Deal: {format_money(deal_amount, currency)} | Fee: {format_money(fee_amount, currency)} | Recv: {format_money(total_received, currency)}\n"
        f"👤 Buyer: {format_user_tag(parsed['buyer'], buyer_id)}\n"
        f"👤 Seller: {format_user_tag(parsed['seller'], seller_id)}\n"
        f"🛡️ Admin: {format_admin_handle(admin)} <code>[{admin.id}]</code>\n"
        f"🕒 Time: <code>{ist_now_str()}</code>{link_line}"
    )


# --- 3. COMMAND: /pclose (Partial Release) ---

@router.message(Command("pclose"))
async def cmd_pclose(message: Message, bot: Bot):
    is_adm, is_super = await check_admin(bot, message)
    if not is_adm:
        return

    parts = message.text.split()
    deal = None
    amt_str = None

    if len(parts) == 2 and message.reply_to_message:
        deal = await db.get_deal_by_card_msg(message.reply_to_message.message_id)
        amt_str = parts[1]
    elif len(parts) >= 3:
        deal = await db.get_deal_by_trade_id(parts[1])
        amt_str = parts[2]
    else:
        await message.reply("⚠️ Format: <code>/pclose #TIDXXXX 500</code> (ya deal card par reply karke <code>/pclose 500</code>)")
        return

    if not deal:
        await message.reply("⚠️ Deal nahi mili.")
        return

    if deal["admin_id"] != message.from_user.id and not is_super:
        await message.reply("🚫 Sirf is deal ka admin ya Super Admin hi partial release kar sakta hai.")
        return

    try:
        amt = Decimal(amt_str.replace(",", ""))
    except InvalidOperation:
        await message.reply("⚠️ Valid amount daalo.")
        return

    updated, err = await db.add_partial_release(deal["trade_id"], amt, message.from_user.id)
    if err:
        await message.reply(f"⚠️ {err}")
        return

    curr = updated["currency"]
    remaining = updated["deal_amount"] - updated["released_amount"]
    actor = message.from_user
    override_note = "\n⚠️ <i>Super Admin Override</i>" if updated["admin_id"] != actor.id else ""

    if updated["status"] == "COMPLETED":
        # Full amount released via partial -> send completion card
        vouch_line = f"Vouch {VOUCH_HANDLE} for {format_money(updated['deal_amount'], curr)} smooth escrow deal"
        text = (
            f"✅ <b>Deal Completed</b>\n"
            f"🆔 <b>Trade ID:</b> #{updated['trade_id']}\n"
            f"📥 <b>Total Received:</b> {format_money(updated['total_received'], curr)}\n"
            f"📤 <b>Released Now:</b> {format_money(amt, curr)}\n"
            f"📤 <b>Total Released:</b> {format_money(updated['released_amount'], curr)}\n\n"
            f"👤 <b>Buyer:</b> {esc(updated['buyer_username'])}\n"
            f"👤 <b>Seller:</b> {esc(updated['seller_username'])}\n\n"
            f"~ {esc(updated['buyer_username'])} and {esc(updated['seller_username'])} are requested to drop the vouch before leaving 👇\n\n"
            f"<code>{vouch_line}</code>\n\n"
            f"🛡️ <b>Escrowed By:</b> {format_admin_handle(actor)}"
        )
        log_title = "LOG: DEAL COMPLETED (VIA PARTIAL)"
    else:
        text = (
            f"🟡 <b>Partial Release Recorded</b>\n"
            f"🆔 <b>Trade ID:</b> #{updated['trade_id']}\n"
            f"📤 <b>Released Now:</b> {format_money(amt, curr)}\n"
            f"📊 <b>Total Released:</b> {format_money(updated['released_amount'], curr)}\n"
            f"⏳ <b>Remaining Hold:</b> {format_money(remaining, curr)}\n"
            f"🛡️ <b>By:</b> {format_admin_handle(actor)}"
        )
        log_title = "LOG: PARTIAL RELEASE"

    await message.reply(text)
    await send_log(
        bot,
        f"🗂 <b>{log_title}</b>\n"
        f"🆔 Trade ID: <code>#{updated['trade_id']}</code>\n"
        f"📤 Released Now: {format_money(amt, curr)} | Remaining: {format_money(remaining, curr)}\n"
        f"🛡️ Action By: {format_admin_handle(actor)} <code>[{actor.id}]</code>{override_note}\n"
        f"🕒 Time: <code>{ist_now_str()}</code>"
    )


# --- 4. COMMANDS: /close & /refund ---

async def handle_finalize(message: Message, bot: Bot, mode: str):
    is_adm, is_super = await check_admin(bot, message)
    if not is_adm:
        return

    parts = message.text.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    deal = await resolve_target_deal(message, arg)

    if not deal:
        await message.reply(f"⚠️ Deal card par reply karo ya Trade ID do (e.g. <code>/{mode} #TIDXXXX</code>).")
        return

    actor = message.from_user
    if deal["admin_id"] != actor.id and not is_super:
        await message.reply("🚫 Sirf is deal ka admin ya Super Admin hi is deal ko close/refund kar sakta hai.")
        return

    new_status = "COMPLETED" if mode == "close" else "REFUNDED"
    updated, err = await db.finalize_deal(deal["trade_id"], new_status, actor.id)
    if err:
        await message.reply(f"⚠️ {err}")
        return

    curr = updated["currency"]
    buyer = esc(updated["buyer_username"])
    seller = esc(updated["seller_username"])
    escrow_admin = f"@{updated['admin_username']}" if updated["admin_username"] else esc(updated["admin_name"])

    if mode == "close":
        vouch_line = f"Vouch {VOUCH_HANDLE} for {format_money(updated['deal_amount'], curr)} smooth escrow deal"
        card = (
            f"✅ <b>Deal Completed</b>\n"
            f"🆔 <b>Trade ID:</b> #{updated['trade_id']}\n"
            f"📥 <b>Total Received:</b> {format_money(updated['total_received'], curr)}\n"
            f"📤 <b>Released:</b> {format_money(updated['deal_amount'], curr)}\n\n"
            f"👤 <b>Buyer:</b> {buyer}\n"
            f"👤 <b>Seller:</b> {seller}\n\n"
            f"~ {buyer} and {seller} are requested to drop the vouch before leaving 👇\n\n"
            f"<code>{vouch_line}</code>\n\n"
            f"🛡️ <b>Escrowed By:</b> {escrow_admin}"
        )
        log_header = "LOG: DEAL COMPLETED"
    else:
        vouch_line = f"Vouch {VOUCH_HANDLE} for {format_money(updated['deal_amount'], curr)} smooth refund deal"
        card = (
            f"↩️ <b>Amount Refunded</b>\n"
            f"🆔 <b>Trade ID:</b> #{updated['trade_id']}\n"
            f"📥 <b>Total Received:</b> {format_money(updated['total_received'], curr)}\n"
            f"💸 <b>Refunded:</b> {format_money(updated['deal_amount'], curr)}\n"
            f"🧾 <b>Escrow Fee:</b> {format_money(updated['fee_amount'], curr)} <i>(Non-refundable)</i>\n\n"
            f"👤 <b>Buyer:</b> {buyer}\n"
            f"👤 <b>Seller:</b> {seller}\n\n"
            f"~ {buyer} and {seller} are requested to drop the vouch before leaving 👇\n\n"
            f"<code>{vouch_line}</code>\n\n"
            f"🛡️ <b>Escrowed By:</b> {escrow_admin}"
        )
        log_header = "LOG: AMOUNT REFUNDED"

    # Reply directly to Deal Started card if possible for clean thread chain
    reply_target_id = updated["deal_card_msg_id"] or message.message_id
    sent = await bot.send_message(
        chat_id=message.chat.id,
        text=card,
        reply_to_message_id=reply_target_id,
    )

    override_note = (
        f"\n⚠️ <b>Super Admin Override</b> (Original Admin: {escrow_admin})"
        if updated["admin_id"] != actor.id
        else ""
    )
    link = build_msg_link(message.chat.id, sent.message_id)
    link_line = f'\n🔗 <a href="{link}">Jump to Group Message</a>' if link else ""

    await send_log(
        bot,
        f"🗂 <b>{log_header}</b>\n"
        f"🆔 Trade ID: <code>#{updated['trade_id']}</code>\n"
        f"💰 Deal: {format_money(updated['deal_amount'], curr)} | Fee: {format_money(updated['fee_amount'], curr)} | Recv: {format_money(updated['total_received'], curr)}\n"
        f"👤 Buyer: {buyer} | Seller: {seller}\n"
        f"🛡️ Closed By: {format_admin_handle(actor)} <code>[{actor.id}]</code>{override_note}\n"
        f"🕒 Time: <code>{ist_now_str()}</code>{link_line}"
    )


@router.message(Command("close"))
async def cmd_close(message: Message, bot: Bot):
    await handle_finalize(message, bot, "close")


@router.message(Command("refund"))
async def cmd_refund(message: Message, bot: Bot):
    await handle_finalize(message, bot, "refund")


# --- 5. COMMAND: /cancel (Super Admin Only - Undo Mistake) ---

@router.message(Command("cancel"))
async def cmd_cancel(message: Message, bot: Bot):
    _, is_super = await check_admin(bot, message)
    if not is_super:
        return

    parts = message.text.split(maxsplit=1)
    arg = parts[1].strip() if len(parts) > 1 else ""
    deal = await resolve_target_deal(message, arg)
    if not deal:
        await message.reply("⚠️ Format: <code>/cancel #TIDXXXX</code> (ya deal card par reply karo).")
        return

    updated, err = await db.finalize_deal(deal["trade_id"], "CANCELLED", message.from_user.id)
    if err:
        await message.reply(f"⚠️ {err}")
        return

    curr = updated["currency"]
    actor = message.from_user
    await message.reply(
        f"🗑️ Deal <b>#{updated['trade_id']}</b> ({format_money(updated['deal_amount'], curr)}) "
        f"permanently cancelled &amp; removed from holdings."
    )
    await send_log(
        bot,
        f"🗑️ <b>LOG: DEAL CANCELLED (DELETED ENTRY)</b>\n"
        f"🆔 Trade ID: <code>#{updated['trade_id']}</code>\n"
        f"💰 Original Amount: {format_money(updated['deal_amount'], curr)}\n"
        f"🛡️ Cancelled By Super Admin: {format_admin_handle(actor)} <code>[{actor.id}]</code>\n"
        f"🕒 Time: <code>{ist_now_str()}</code>"
    )


# --- 6. COMMANDS: /hold, /holds, /volume, /pending ---

def format_dual(inr: Decimal, usdt: Decimal) -> str:
    parts = []
    if inr > 0:
        parts.append(f"₹{inr:,.2f}")
    if usdt > 0:
        parts.append(f"{usdt:,.2f} USDT")
    return " | ".join(parts) if parts else "₹0.00"


@router.message(Command("hold"))
async def cmd_hold(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return

    rows = await db.get_holdings(today_only=True)
    if not rows:
        await message.reply(f"📊 <b>Today's Active Holding ({ist_date_str()})</b>\n\nKoi active deal hold par nahi hai.")
        return

    lines = [f"📊 <b>Today's Active Holding ({ist_date_str()})</b>\n"]
    tot_inr, tot_usdt = Decimal("0"), Decimal("0")
    for r in rows:
        tot_inr += r["inr_hold"]
        tot_usdt += r["usdt_hold"]
        uname = f" (@{r['username']})" if r["username"] else ""
        lines.append(
            f"👤 <b>{esc(r['full_name'])}</b>{uname}: {format_dual(r['inr_hold'], r['usdt_hold'])} <i>({r['active_deals']})</i>"
        )

    lines.append(f"\n💰 <b>Total Today Hold:</b> {format_dual(tot_inr, tot_usdt)}")
    await message.reply("\n".join(lines))


@router.message(Command("holds"))
async def cmd_holds(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return

    rows = await db.get_holdings(today_only=False)
    if not rows:
        await message.reply("🔐 <b>Live Admin Holding (All-Time)</b>\n\nAbhi koi bhi pending deal hold par nahi hai.")
        return

    lines = ["🔐 <b>Live Admin Holding (Active Deals)</b>\n"]
    tot_inr, tot_usdt = Decimal("0"), Decimal("0")
    for r in rows:
        tot_inr += r["inr_hold"]
        tot_usdt += r["usdt_hold"]
        uname = f" (@{r['username']})" if r["username"] else ""
        lines.append(
            f"👤 <b>{esc(r['full_name'])}</b>{uname}: {format_dual(r['inr_hold'], r['usdt_hold'])} <i>({r['active_deals']} deals)</i>"
        )

    lines.append(f"\n🏦 <b>Total Active Holding:</b> {format_dual(tot_inr, tot_usdt)}")
    await message.reply("\n".join(lines))


@router.message(Command("volume"))
async def cmd_volume(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return

    rows = await db.get_all_time_volume()
    if not rows:
        await message.reply("🏆 <b>All-Time Admin Volume</b>\n\nAbhi tak koi deal finalize nahi hui hai.")
        return

    lines = ["🏆 <b>All-Time Admin Volume</b>\n"]
    tot_inr, tot_usdt = Decimal("0"), Decimal("0")
    for r in rows:
        tot_inr += r["inr_vol"]
        tot_usdt += r["usdt_vol"]
        uname = f" (@{r['username']})" if r["username"] else ""
        lines.append(
            f"👤 <b>{esc(r['full_name'])}</b>{uname}: {format_dual(r['inr_vol'], r['usdt_vol'])} <i>({r['total_deals']} deals)</i>"
        )

    lines.append(f"\n💰 <b>Total Escrow Volume:</b> {format_dual(tot_inr, tot_usdt)}")
    await message.reply("\n".join(lines))


@router.message(Command("pending"))
async def cmd_pending(message: Message, bot: Bot):
    is_adm, _ = await check_admin(bot, message)
    if not is_adm:
        return

    rows = await db.get_pending_deals()
    if not rows:
        await message.reply("✅ Abhi koi bhi pending deal nahi hai.")
        return

    lines = [f"⏳ <b>Active Pending Deals ({len(rows)})</b>\n"]
    for d in rows:
        rem = d["deal_amount"] - d["released_amount"]
        adm = f"@{d['live_admin_username']}" if d["live_admin_username"] else esc(d["admin_name"])
        lines.append(
            f"• <code>#{d['trade_id']}</code> — {format_money(rem, d['currency'])} | "
            f"{esc(d['buyer_username'])} ↔ {esc(d['seller_username'])} | 🛡️ {adm}"
        )

    await message.reply("\n".join(lines))


# --- 7. PASSIVE GROUP LISTENER (User Cache + Auto-Fee Quote) ---

@router.message(F.chat.type.in_({ChatType.GROUP, ChatType.SUPERGROUP}))
async def passive_group_listener(message: Message):
    if not is_allowed_group(message):
        return

    # Always update user cache for numeric ID tracking
    if message.from_user and not message.from_user.is_bot:
        await db.upsert_user(
            message.from_user.id,
            message.from_user.username,
            message.from_user.full_name,
        )

    # Ignore commands from non-admins silently
    text = message.text or ""
    if text.startswith("/"):
        return

    # Auto-detect deal form and reply ONLY with fee
    parsed = parse_deal_form(text)
    if parsed:
        fee = calculate_fee(parsed["amount"], parsed["currency"])
        if parsed["currency"] == "USDT":
            await message.reply(f"💸 <b>Escrow Fee:</b> {fee:,.2f} USDT (2%)")
        else:
            fee_str = f"₹{int(fee):,}" if fee == int(fee) else f"₹{fee:,.2f}"
            await message.reply(f"💸 <b>Escrow Fee:</b> {fee_str}")


# --- 8. NIGHTLY AUTO REPORT (11:59 PM IST) ---

async def nightly_report_job(bot: Bot):
    completed, refunded, pending, admin_today = await db.get_nightly_summary()

    lines = [
        f"📅 <b>DAILY CLOSING REPORT — {ist_date_str()}</b>\n",
        f"✅ <b>Completed Today:</b> {completed['cnt']} deals ({format_dual(completed['inr'], completed['usdt'])})",
        f"↩️ <b>Refunded Today:</b> {refunded['cnt']} deals ({format_dual(refunded['inr'], refunded['usdt'])})",
        f"⏳ <b>Still Pending (All-Time):</b> {pending['cnt']} deals ({format_dual(pending['inr'], pending['usdt'])})",
    ]

    if admin_today:
        lines.append("\n👥 <b>Admin-Wise Finalized Today:</b>")
        for r in admin_today:
            uname = f" (@{r['username']})" if r["username"] else ""
            lines.append(f"• <b>{esc(r['full_name'])}</b>{uname}: {format_dual(r['inr'], r['usdt'])}")

    await send_log(bot, "\n".join(lines))


# --- 9. HEALTH CHECK SERVER (For Render + UptimeRobot) ---

async def handle_root(request: web.Request) -> web.Response:
    return web.Response(text="ANTMAN Escrow Bot is Alive!", status=200)


async def handle_health(request: web.Request) -> web.Response:
    return web.Response(text="OK", status=200)


async def start_health_server():
    app = web.Application()
    app.router.add_get("/", handle_root)
    app.router.add_get("/health", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logging.info(f"Health server running on port {PORT}")


async def main():
    if not BOT_TOKEN or not DATABASE_URL:
        raise ValueError("BOT_TOKEN aur DATABASE_URL environment variables set karo!")

    await db.connect()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    # Start 11:59 PM IST scheduler
    scheduler = AsyncIOScheduler(timezone=IST)
    scheduler.add_job(
        nightly_report_job,
        CronTrigger(hour=23, minute=59, timezone=IST),
        args=[bot],
    )
    scheduler.start()

    # Start HTTP health endpoint for Render/UptimeRobot
    await start_health_server()

    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
