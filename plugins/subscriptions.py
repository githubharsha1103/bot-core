from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, LabeledPrice, Message

from pyrogram.errors import MessageNotModified
from utils import get_message, storage, custom_filters, SUBSCRIPTIONS
from logic import (
    current_plan,
    discounted_price as _discounted_price,
    is_promo_cancel,
    parse_subscription,
    promo_percent,
    subscription_expiry,
    subscription_is_active,
)

import logging
from datetime import datetime

durations = {
    7: '1 week',
    30: '1 month',
    90: '3 months',
    180: '6 months',
    360: '1 year'
}

def get_discounted_price(price, discount_percent):
    return _discounted_price(price, discount_percent)

def _active_discount(user, plan=None):
    """(percent, code) for the user's promo, 0 when inactive/expired."""
    try:
        discount = int(user.get("promo_discount") or 0)
    except (TypeError, ValueError):
        discount = 0
    if discount <= 0:
        return 0, None
    active, percent = is_promo_active(user.get("promo_code"), plan)
    if not active:
        return 0, None
    return int(percent), user.get("promo_code")

async def process_promo_code(client, message, code, user):
    lang = user.get("lang", "en")
    code = (code or "").strip().upper()

    promocodes = SUBSCRIPTIONS.get("promocodes", {})
    promo_data = promocodes.get(code)

    if promo_data and promo_data.get("active"):
        premium_pct = promo_percent(promo_data, "premium")
        vip_pct = promo_percent(promo_data, "vip")
        await storage.set_user(message.chat.id, {
            "status": "standby",
            "promo_discount": max(premium_pct, vip_pct),
            "promo_discount_premium": premium_pct,
            "promo_discount_vip": vip_pct,
            "promo_code": code
        })
        await message.reply(
            f"🎉 Promo applied! Premium {premium_pct}% off · "
            f"💋 Flirty VIP {vip_pct}% off")
        # Show packages for the plan the user is not already on top of:
        # VIP users extend VIP, everyone else sees Premium first.
        await premium_command(client, message,
                              vip=current_plan(user.get("subscription")) == "vip")
    else:
        await storage.set_user(message.chat.id, {"status": "standby"})
        await message.reply(get_message(lang, "promocode.invalid"))

def is_promo_active(code, plan=None):
    try:
        promo = SUBSCRIPTIONS.get("promocodes", {}).get(code)
        if promo and isinstance(promo, dict) and promo.get("active"):
            return True, promo_percent(promo, plan)
        return False, 0
    except Exception:
        return False, 0

def _expiry_str(sub_data):
    expires_at = subscription_expiry(sub_data)
    return expires_at.strftime("%d/%m/%Y") if expires_at else "-"

def _plan_buttons(lang, plan_now, vip):
    """Context-aware buy/extend/upgrade buttons; never a dead end."""
    buttons = []
    if plan_now == "vip":
        buttons.append([InlineKeyboardButton(
            get_message(lang, "subscription.btn_extend_vip"), callback_data="vip_buy")])
    elif plan_now == "premium":
        if vip:
            buttons.append([InlineKeyboardButton(
                get_message(lang, "subscription.btn_buy_vip"), callback_data="vip_buy")])
            buttons.append([InlineKeyboardButton(
                get_message(lang, "subscription.btn_extend"), callback_data="premium_buy")])
        else:
            buttons.append([InlineKeyboardButton(
                get_message(lang, "subscription.btn_extend"), callback_data="premium_buy")])
            buttons.append([InlineKeyboardButton(
                get_message(lang, "subscription.btn_buy_vip"), callback_data="vip_buy")])
    else:
        buttons.append([InlineKeyboardButton(
            get_message(lang, "subscription.btn_buy_vip" if vip else "subscription.btn_buy"),
            callback_data="vip_buy" if vip else "premium_buy")])
    if vip:
        # VIP filters entry point; non-VIP users get the upgrade
        # prompt from the handler instead of the settings UI.
        buttons.append([InlineKeyboardButton(
            get_message(lang, "vip.btn_filters"), callback_data="vip_filters")])
        if plan_now in ("premium", "vip"):
            buttons.append([InlineKeyboardButton(
                get_message(lang, "vip.btn_reconnect_dashboard"),
                callback_data="reconnect_last")])
        buttons.append([InlineKeyboardButton(
            get_message(lang, "gift.btn_my_gifts"), callback_data="my_gifts")])
    return buttons

async def _render_plan(client, message, user, vip, edit=False):
    lang = user.get("lang", "en") if user else "en"
    sub_data = parse_subscription(user.get("subscription")) if user else {}
    plan_now = current_plan(sub_data)

    if plan_now:
        status = get_message(lang, "subscription.status_active").format(
            expiry=_expiry_str(sub_data), plan=plan_now.capitalize())
        # A Premium user asking for VIP (or vice versa) still sees the
        # other plan's benefits, not just their current status.
        if vip and plan_now == "premium":
            text = status + "\n\n" + get_message(lang, "subscription.info_vip")
        elif not vip and plan_now == "vip":
            text = status + "\n\n" + get_message(lang, "subscription.info_vip")
        else:
            text = status
    else:
        text = get_message(lang, "subscription.info_vip" if vip else "subscription.info")

    markup = InlineKeyboardMarkup(_plan_buttons(lang, plan_now, vip))
    try:
        if edit:
            await message.edit_text(text, reply_markup=markup)
        else:
            await message.reply(text, reply_markup=markup)
    except MessageNotModified:
        pass

@Client.on_message(filters.command(["premium", "vip"]) & filters.private)
@Client.on_message(filters.regex(r"^💎") & filters.private & filters.text)
@Client.on_message(filters.regex(r"^👑 VIP$") & filters.private & filters.text)
@Client.on_message(filters.regex(r"^💋") & filters.private & filters.text)
async def premium_command(client: Client, message: Message, back=False, vip=False):
    user = await storage.get_user(message.chat.id)
    if not user:
        return

    if getattr(message, "command", None):
        if message.command[0] == "vip":
            vip = True
    elif message.text and message.text.startswith(("👑", "💋")):
        vip = True

    await _render_plan(client, message, user, vip, edit=back)
    message.stop_propagation()

@Client.on_message(filters.command("promocode") & filters.private)
async def promocode_command(client: Client, message: Message):
    user = await storage.get_user(message.chat.id)
    if not user:
        return
    lang = user.get("lang", "en")

    if len(message.command) > 1:
        code = message.command[1]
        if is_promo_cancel(code):
            await storage.set_user(message.chat.id, {"status": "standby"})
            await message.reply(get_message(lang, "promocode.cancelled"))
        else:
            await process_promo_code(client, message, code, user)
    else:
        await storage.set_user(message.chat.id, {"status": "waiting_promo"})
        await message.reply(
            get_message(lang, "promocode.text_input"),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(get_message(lang, "promocode.cancel_btn"),
                                     callback_data="promo_cancel")
            ]])
        )
    message.stop_propagation()

@Client.on_callback_query(filters.regex("^promo_cancel$"))
async def promo_cancel(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    lang = user.get("lang", "en") if user else "en"
    await storage.set_user(call.from_user.id, {"status": "standby"})
    await call.answer()
    if call.message and call.message.chat:
        try:
            await call.message.edit_text(get_message(lang, "promocode.cancelled"))
        except MessageNotModified:
            pass

@Client.on_message(custom_filters.status("waiting_promo") & filters.text & ~filters.bot)
async def promo_input_handler(client: Client, message: Message):
    user = await storage.get_user(message.chat.id)
    if not user:
        return
    # Commands and typed "Cancel" leave promo entry instead of being
    # swallowed as (invalid) promo codes.
    if is_promo_cancel(message.text):
        await storage.set_user(message.chat.id, {"status": "standby"})
        if not (message.text or "").strip().startswith("/"):
            await message.reply(get_message(user.get("lang", "en"), "promocode.cancelled"))
            message.stop_propagation()
        return
    await process_promo_code(client, message, message.text, user)
    message.stop_propagation()

async def _show_packages(client, call: CallbackQuery, plan_key):
    user = await storage.get_user(call.from_user.id)
    if not user:
        await call.answer()
        return
    lang = user.get("lang", "en")
    plan_now = current_plan(user.get("subscription"))

    # Buying Premium while VIP is active would downgrade paid time.
    if plan_key == "premium" and plan_now == "vip":
        await call.answer(get_message(lang, "subscription.already_vip"), show_alert=True)
        if call.message and call.message.chat:
            await _render_plan(client, call.message, user, vip=True, edit=True)
        return

    discount_percent, _ = _active_discount(user, plan_key)
    buttons = []
    for package in SUBSCRIPTIONS[plan_key]["packages"]:
        price_stars = package["price"][0]
        if discount_percent > 0:
            display_price = f"{int(get_discounted_price(price_stars, discount_percent))} ⭐ ({discount_percent}%)"
        else:
            display_price = f"{price_stars} ⭐"
        buttons.append(
            [InlineKeyboardButton(
                f"{display_price} - {get_message(lang, 'subscription.days.' + str(package['duration']))}",
                callback_data=f"pay_{'P' if plan_key == 'premium' else 'V'}{package['id']}"
            )]
        )

    back_cb = "premium_back" if plan_key == "premium" else "vip_back"
    buttons.append([InlineKeyboardButton(get_message(lang, "subscription.back"), callback_data=back_cb)])

    await call.answer()
    if call.message and call.message.chat:
        try:
            await call.message.edit(
                get_message(lang, "subscription.packages"),
                reply_markup=InlineKeyboardMarkup(buttons)
            )
        except MessageNotModified:
            pass

@Client.on_callback_query(filters.regex("^premium_buy$"))
async def premium_buy(client: Client, call: CallbackQuery):
    await _show_packages(client, call, "premium")

@Client.on_callback_query(filters.regex("^vip_buy$"))
async def vip_buy(client: Client, call: CallbackQuery):
    await _show_packages(client, call, "vip")

@Client.on_callback_query(filters.regex("^pay_"))
async def pay_package(client: Client, call: CallbackQuery):
    # data format: pay_P1 or pay_V1
    try:
        data_str = call.data.split("_")[1]
        plan_type = data_str[0]
        package_id = int(data_str[1:])
        if plan_type not in ("P", "V"):
            raise ValueError(plan_type)
    except (IndexError, ValueError):
        return await call.answer("Package not found", show_alert=True)

    user = await storage.get_user(call.from_user.id)
    if not user:
        return await call.answer()
    lang = user.get("lang", "en")
    plan_key = "premium" if plan_type == "P" else "vip"

    if plan_key == "premium" and current_plan(user.get("subscription")) == "vip":
        await call.answer(get_message(lang, "subscription.already_vip"), show_alert=True)
        if call.message and call.message.chat:
            await _render_plan(client, call.message, user, vip=True, edit=True)
        return

    package = next((p for p in SUBSCRIPTIONS[plan_key]["packages"] if p["id"] == package_id), None)
    if not package:
        return await call.answer("Package not found", show_alert=True)

    buttons = [[InlineKeyboardButton(get_message(lang, "subscription.pay_btn"), callback_data=f"paymethod_stars_{plan_type}_{package_id}")]]
    back_cb = "premium_buy" if plan_type == "P" else "vip_buy"
    buttons.append([InlineKeyboardButton(get_message(lang, "subscription.back"), callback_data=back_cb)])

    await call.answer()
    if call.message and call.message.chat:
        try:
            await call.message.edit(
                get_message(lang, "subscription.payment_method"),
                reply_markup=InlineKeyboardMarkup(buttons)
            )
        except MessageNotModified:
            pass

@Client.on_callback_query(filters.regex("^premium_back$"))
async def premium_back(client: Client, call: CallbackQuery):
    await call.answer()
    user = await storage.get_user(call.from_user.id)
    if user and call.message and call.message.chat:
        await _render_plan(client, call.message, user, vip=False, edit=True)

@Client.on_callback_query(filters.regex("^vip_back$"))
async def vip_back(client: Client, call: CallbackQuery):
    await call.answer()
    user = await storage.get_user(call.from_user.id)
    if user and call.message and call.message.chat:
        await _render_plan(client, call.message, user, vip=True, edit=True)

@Client.on_callback_query(filters.regex("^paymethod_"))
async def select_payment_method(client: Client, call: CallbackQuery):
    data = call.data.split("_")
    # paymethod_stars_P_123 -> ['paymethod', 'stars', 'P', '123']
    if len(data) != 4 or data[1] != "stars" or data[2] not in ("P", "V"):
        return await call.answer("Only Telegram Stars payments are available.", show_alert=True)

    user = await storage.get_user(call.from_user.id)
    if not user:
        return await call.answer()
    lang = user.get("lang", "en")

    plan_type = data[2]
    try:
        package_id = int(data[3])
    except ValueError:
        return await call.answer("Package not found", show_alert=True)

    plan_key = "premium" if plan_type == "P" else "vip"
    if plan_key == "premium" and current_plan(user.get("subscription")) == "vip":
        return await call.answer(get_message(lang, "subscription.already_vip"), show_alert=True)

    info_package = next((p for p in SUBSCRIPTIONS[plan_key]["packages"] if p["id"] == package_id), None)
    if not info_package:
        return await call.answer("Package not found", show_alert=True)

    price_stars_final = info_package["price"][0]
    discount_percent, _ = _active_discount(user, plan_key)
    if int(user.get("promo_discount") or 0) > 0 and discount_percent == 0 and not is_promo_active(user.get("promo_code"))[0]:
        await storage.set_user(call.from_user.id, {"promo_discount": 0, "promo_code": ""})
        await call.answer(get_message(lang, "promocode.expired_alert"), show_alert=True)
        if call.message and call.message.chat:
            await _render_plan(client, call.message, user, vip=plan_key == "vip", edit=True)
        return
    if discount_percent > 0:
        price_stars_final = int(get_discounted_price(price_stars_final, discount_percent))

    plan_title = "Premium" if plan_key == "premium" else "VIP"
    get_link = await client.create_invoice_link(
        title=f"{plan_title} {durations[info_package['duration']]} | {call.from_user.id}",
        description=f"Buy {plan_key} subscription",
        payload=f"{plan_key}-{package_id}",
        provider_token='',
        start_parameter="1",
        currency="XTR",
        prices=[
            LabeledPrice(f"{plan_title} Subscription", price_stars_final)
        ],
        subscription_period = 2592000 if info_package['duration'] == 30 else None
    )

    await call.answer()
    if call.message and call.message.chat:
        await call.edit_message_text(
            get_message(lang, "subscription.pay_info"),
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(get_message(lang, "subscription.pay_btn"), url=get_link)]])
        )
