import asyncio
import logging
import re
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup,
    ReplyKeyboardMarkup, KeyboardButton
)
from telegram.ext import (
    ApplicationBuilder, CommandHandler, MessageHandler,
    CallbackQueryHandler, ContextTypes, filters
)
from app.config import settings
from app.db import init_db
from app.verify import (
    create_order, verify_reference, list_review_queue,
    get_order, my_orders, public_stats,
    latest_pending_order, list_pending_orders,
    get_user_state, set_user_state, get_user_state_payload,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)

ADMIN = settings.admin_id_set

def is_admin(uid: int) -> bool:
    return uid in ADMIN


LOCK_MESSAGE = (
    "🔒 This bot is private.\n\n"
    "Not accepting new users right now."
)

def main_menu_kb() -> ReplyKeyboardMarkup:
    kb = [
        [KeyboardButton("🆕  New Order"),    KeyboardButton("✅  Verify Payment")],
        [KeyboardButton("📋  My Orders"),    KeyboardButton("❓  Help")],
    ]
    if True:  # same menu for everyone; admin extras via /admin
        pass
    return ReplyKeyboardMarkup(kb, resize_keyboard=True, is_persistent=True)

def admin_menu_kb() -> ReplyKeyboardMarkup:
    kb = [
        [KeyboardButton("🆕  New Order"),    KeyboardButton("✅  Verify Payment")],
        [KeyboardButton("📋  My Orders"),    KeyboardButton("❓  Help")],
        [KeyboardButton("🛠  Admin Panel")],
    ]
    return ReplyKeyboardMarkup(kb, resize_keyboard=True, is_persistent=True)

# ---------- helpers ----------

def fmt_order_brief(o) -> str:
    return f"`{o['public_ref']}`  •  {o['unique_amount']} ETB"

def money(v) -> str:
    try:
        return f"{float(v):.2f}"
    except Exception:
        return str(v)

# ---------- entry ----------

async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE):
    logging.error("handler error", exc_info=ctx.error)
    try:
        if isinstance(update, Update) and update.effective_message:
            await update.effective_message.reply_text(
                f"error: {type(ctx.error).__name__}: {ctx.error}"
            )
    except Exception:
        pass

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    set_user_state(uid, None)
    kb = admin_menu_kb() if is_admin(uid) else main_menu_kb()
    text = (
        "👋 Welcome to *Telebirr Verify*\n\n"
        "Use the buttons below:\n"
        "• 🆕 New Order — start a payment\n"
        "• ✅ Verify Payment — paste the SMS reference\n"
        "• 📋 My Orders — see your history\n"
        "• ❓ Help — how it works"
    )
    await update.message.reply_text(text, reply_markup=kb)

# ---------- new order ----------

async def new_order_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    set_user_state(uid, "awaiting_amount")
    await update.message.reply_text(
        "💵 *New Order*\n\nHow much? Send a number in ETB (e.g. `500` or `1.50`).",

    )

async def _create_and_show(update_or_msg, uid: int, amount: float, method: str):
    o = await create_order(amount, owner_id=uid, method=method)
    set_user_state(uid, None)

    verify_kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("✅ Verify Payment", callback_data=f"verify_order:{o['order_ref']}"),
    ]])

    method_label = "Telebirr" if method == "telebirr" else "CBE"

    if method == "telebirr":
        dest_block = (
            f"Send exactly:  {money(o['pay_exact_amount'])} ETB\n"
            f"To number:  {o['pay_to']}\n"
            f"Name:  {settings.telebirr_merchant_name}"
        )
    else:
        dest_block = (
            f"Send exactly:  {money(o['pay_exact_amount'])} ETB\n"
            f"To account:  {o['pay_to']}\n"
            f"Name:  {settings.cbe_merchant_name}"
        )

    text = (
        f"✅ Order created ({method_label})\n\n"
        f"Order code:  {o['order_ref']}\n"
        f"{dest_block}\n"
        f"Expires:  {o['expires_at'][:19]} UTC\n\n"
        f"⚠️ The amount is unique — send exactly this number.\n"
        f"When you get the SMS confirmation, tap ✅ Verify Payment and paste the reference."
    )

    if hasattr(update_or_msg, "reply_text"):
        await update_or_msg.reply_text(text, reply_markup=verify_kb)
    else:
        await update_or_msg.message.reply_text(text, reply_markup=verify_kb)


async def handle_amount(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    txt = update.message.text.strip().replace(",", "")
    try:
        amount = float(txt)
        if amount <= 0:
            raise ValueError
    except ValueError:
        await update.message.reply_text("That's not a number. Send something like 500 or 1.50.")
        return

    set_user_state(uid, "awaiting_method", {"amount": amount})
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📱 Telebirr", callback_data="pick_method:telebirr")],
        [InlineKeyboardButton("🏦 CBE",      callback_data="pick_method:cbe")],
    ])
    await update.message.reply_text(
        f"Amount: {amount:.2f} ETB — choose method:",
        reply_markup=kb,
    )


async def verify_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    pendings = list_pending_orders(uid, 10)

    if not pendings:
        await update.message.reply_text(
            "You have no pending orders.\nTap 🆕 *New Order* first.",

        )
        return

    if len(pendings) == 1:
        o = pendings[0]
        set_user_state(uid, "awaiting_reference", {"order_ref": o["public_ref"]})
        await update.message.reply_text(
            f"✅ *Verify Payment*\n\n"
            f"Order:  `{o['public_ref']}`\n"
            f"Amount:  {money(o['unique_amount'])} ETB\n\n"
            f"Now paste the payment reference or CBE link from the SMS.\n"
            f"(Looks like `DIO13ITXCV`.)",

        )
        return

    # multiple pending — let user pick
    rows = []
    for o in pendings:
        rows.append([InlineKeyboardButton(
            f"{o['public_ref']}  —  {money(o['unique_amount'])} ETB",
            callback_data=f"pick_order:{o['public_ref']}"
        )])
    await update.message.reply_text(
        "You have multiple pending orders. Which one are you verifying?",
        reply_markup=InlineKeyboardMarkup(rows),
    )

async def handle_reference(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    state, _ = get_user_state(uid)
    if state != "awaiting_reference":
        return False  # not our state

    payload = get_user_state_payload(uid) or {}
    order_ref = payload.get("order_ref")
    if not order_ref:
        set_user_state(uid, None)
        await update.message.reply_text("Session lost. Tap ✅ Verify Payment again.")
        return True

    raw = update.message.text.strip()
    if len(raw) < 6:
        await update.message.reply_text("That doesn't look like a reference. Try again.")
        return True

    o_tmp = get_order(order_ref, requester_id=uid, is_admin=is_admin(uid))
    method_tmp = (o_tmp.get("method") or "telebirr").lower() if o_tmp else "telebirr"
    fetch_label = "🔍 Checking with CBE..." if method_tmp == "cbe" else "🔍 Checking with Telebirr..."
    msg = await update.message.reply_text(fetch_label)
    try:
        r = await verify_reference(order_ref, raw, requester_id=uid, is_admin=is_admin(uid))
    except Exception as e:
        await msg.edit_text(f"⚠️ error: {type(e).__name__}: {e}")
        set_user_state(uid, None)
        return True

    set_user_state(uid, None)

    if r.get("ok"):
        header = "✅ *Already verified*" if r.get("note") else "✅ *Payment verified!*"
        await msg.edit_text(
            f"{header}\n\n"
            f"Order:  `{order_ref}`\n"
            f"Amount:  *{money(r.get('amount'))} ETB*\n"
            f"Ref:  `{r.get('transaction_id')}`\n"
            f"Paid:  {r.get('paid_at')}\n\n"
            f"You're all set. Thanks!",

        )
    else:
        reason = r.get("reason", "unknown")
        friendly = {
            "order_not_found": "Order not found.",
            "not_your_order": "That order isn't yours.",
            "reference not found": "Telebirr says this reference doesn't exist.",
            "invalid_reference: telebirr returned the 'not correct' stub":
                "Telebirr says this reference doesn't exist.",
            "invalid_reference_format": "Reference format looks wrong.",
            "duplicate_transaction": "This reference was already used on another order.",
        }.get(reason, reason)
        await msg.edit_text(
            f"❌ *Verification failed*\n\n"
            f"Order:  `{order_ref}`\n"
            f"Reason:  {friendly}",

        )
    return True

# ---------- my orders ----------

async def my_orders_btn(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    rows = my_orders(uid, 10)
    if not rows:
        await update.message.reply_text(
            "You have no orders yet.\nTap 🆕 *New Order* to start.",

        )
        return
    lines = ["📋 *Your recent orders*", ""]
    for r in rows:
        icon = {"paid": "✅", "pending": "⏳", "expired": "⌛",
                "cancelled": "🚫", "rejected": "❌"}.get(r["status"], "•")
        lines.append(
            f"{icon}  `{r['public_ref']}`  —  {money(r['unique_amount'])} ETB  —  {r['status']}"
        )
    await update.message.reply_text("\n".join(lines))

# ---------- help ----------

async def help_btn(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❓ *How it works*\n\n"
        "1️⃣  Tap 🆕 *New Order* and type the amount you want to receive.\n"
        "2️⃣  Send *exactly* the amount shown to the Telebirr number.\n"
        "3️⃣  You'll get an SMS with a reference like `DIO13ITXCV`.\n"
        "4️⃣  Tap ✅ *Verify Payment* and paste that reference.\n"
        "5️⃣  Done — the bot confirms and marks your order as paid.\n\n"
        "The amount is unique per order, so don't round it. Send what the bot says.",

    )

# ---------- admin panel ----------

async def admin_panel(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    uid = update.effective_user.id
    if not is_admin(uid):
        return
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("📊 Stats",      callback_data="admin:stats")],
        [InlineKeyboardButton("🧾 Review queue", callback_data="admin:queue")],
    ])
    await update.message.reply_text("🛠 *Admin Panel*", reply_markup=kb)

async def admin_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    uid = q.from_user.id
    if not is_admin(uid):
        await q.answer("admin only", show_alert=True)
        return
    action = q.data.split(":", 1)[1]
    await q.answer()

    if action == "stats":
        s = public_stats()
        await q.message.reply_text(
            f"📊 *Stats*\n\n"
            f"Total:     {s['total']}\n"
            f"Paid:      {s['paid']}\n"
            f"Pending:   {s['pending']}",

        )
    elif action == "queue":
        rows = list_review_queue(10)
        if not rows:
            await q.message.reply_text("Queue is empty.")
            return
        lines = ["🧾 *Review queue*", ""]
        for r in rows[:10]:
            lines.append(
                f"`{r['reference']}`  {money(r['amount'])} ETB\n   _{r.get('reject_reason')}_"
            )
        await q.message.reply_text("\n".join(lines))

# ---------- generic routing ----------

BUTTON_NEW     = "🆕  New Order"
BUTTON_VERIFY  = "✅  Verify Payment"
BUTTON_ORDERS  = "📋  My Orders"
BUTTON_HELP    = "❓  Help"
BUTTON_ADMIN   = "🛠  Admin Panel"

async def button_router(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    txt = update.message.text.strip()
    uid = update.effective_user.id

    if txt == BUTTON_NEW:
        await new_order_start(update, ctx); return
    if txt == BUTTON_VERIFY:
        await verify_start(update, ctx); return
    if txt == BUTTON_ORDERS:
        await my_orders_btn(update, ctx); return
    if txt == BUTTON_HELP:
        await help_btn(update, ctx); return
    if txt == BUTTON_ADMIN and is_admin(uid):
        await admin_panel(update, ctx); return

    # not a button — route by state
    state, _ = get_user_state(uid)
    if state == "awaiting_amount":
        await handle_amount(update, ctx); return
    if state == "awaiting_reference":
        handled = await handle_reference(update, ctx)
        if handled: return

    # fallback
    await update.message.reply_text("Tap a button below 👇",
                                    reply_markup=admin_menu_kb() if is_admin(uid) else main_menu_kb())

async def on_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data

    if data.startswith("pick_method:"):
        method = data.split(":", 1)[1]
        payload = get_user_state_payload(q.from_user.id) or {}
        amount = payload.get("amount")
        if not amount:
            await q.answer("Session lost. Start again.", show_alert=True)
            return
        await q.answer()
        try:
            await q.message.edit_text(f"Creating {method.upper()} order for {float(amount):.2f} ETB...")
        except Exception:
            pass
        await _create_and_show(q.message, q.from_user.id, float(amount), method)
        return

    if data.startswith("copy_amt:") or data.startswith("copy_num:"):
        await q.answer(text=data.split(":", 1)[1], show_alert=False)
        return
    if data.startswith("verify_order:"):
        order_ref = data.split(":", 1)[1]
        o = get_order(order_ref, requester_id=q.from_user.id, is_admin=is_admin(q.from_user.id))
        if not o:
            await q.answer("Order not found", show_alert=True); return
        if o["status"] != "pending":
            await q.answer(f"Order is {o['status']}", show_alert=True); return
        set_user_state(q.from_user.id, "awaiting_reference", {"order_ref": order_ref})
        await q.answer()
        method = (o.get("method") or "telebirr").lower()
        if method == "cbe":
            hint = "Now paste the CBE link from the SMS.\n(Starts with https://mbreciept.cbe.com.et/v2-...)"
        else:
            hint = "Now paste the payment reference or CBE link from the SMS.\n(Looks like DIO13ITXCV.)"
        await q.message.reply_text(
            f"✅ *Verify Payment*\n\n"
            f"Order:  `{order_ref}`\n"
            f"Amount:  {money(o['unique_amount'])} ETB\n\n"
            f"{hint}",

        )
        return
    if data.startswith("pick_order:"):
        order_ref = data.split(":", 1)[1]
        o = get_order(order_ref, requester_id=q.from_user.id, is_admin=is_admin(q.from_user.id))
        if not o:
            await q.answer("Order not found", show_alert=True); return
        set_user_state(q.from_user.id, "awaiting_reference", {"order_ref": order_ref})
        await q.answer()
        await q.message.reply_text(
            f"Order:  `{order_ref}`\n"
            f"Amount:  {money(o['unique_amount'])} ETB\n\n"
            f"Now paste the payment reference or CBE link from the SMS.",

        )
        return
    if data.startswith("admin:"):
        await admin_callback(update, ctx); return

async def on_command_fallback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    # keep /start and /admin alive, silence the rest
    await start(update, ctx)

def main():
    try:
        asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    init_db()
    app = ApplicationBuilder().token(settings.bot_token).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("admin", admin_panel))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, button_router))
    app.add_handler(MessageHandler(filters.COMMAND, on_command_fallback))
    app.add_error_handler(on_error)
    print("bot live, Roba.")
    app.run_polling(drop_pending_updates=True)

if __name__ == "__main__":
    main()
