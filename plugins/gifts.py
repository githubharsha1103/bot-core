"""In-chat gifts: /gift command + Send Gift button.

Gifts are own-bot Stars invoices (bot keeps 100%). Receiver gets a
notification and a permanent gift count/badge shown on match screens.
Anonymous: never reveals who sent it. Both sides must be 18+ (stored age).
"""
from pyrogram import Client, filters
from pyrogram.types import (
    CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup,
    LabeledPrice, Message,
)
import time

from utils import get_message, storage
from logic import GIFTS, GIFT_LAST_PARTNER_WINDOW, gift_badge, gift_eligible, top_gift


async def _gift_target(user):
    """Current partner, else last partner within the post-chat window."""
    in_chat = int(user.get("in_chat") or 0)
    if in_chat:
        return in_chat, False
    last = int(user.get("last_partner") or 0)
    ended = int(user.get("last_chat_ended_at") or 0)
    if last and ended and time.time() - ended <= GIFT_LAST_PARTNER_WINDOW:
        return last, True
    return 0, False


def _gift_keyboard(lang, partner_id):
    rows, row = [], []
    for gift_id, gift in GIFTS.items():
        row.append(InlineKeyboardButton(
            f"{gift['emoji']} {gift['name']} · {gift['price']} ⭐",
            callback_data=f"gift:buy:{gift_id}:{partner_id}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


async def _show_gifts(client, user_id, user, reply_to=None):
    lang = user.get("lang")
    partner_id, is_last = await _gift_target(user)
    if not partner_id:
        text = get_message(lang, "gift.no_chat")
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(get_message(lang, "gift.btn_find"),
                                 callback_data="gift:find")]])
    else:
        partner = await storage.get_user(partner_id)
        if not partner or not gift_eligible(user, partner):
            text = get_message(lang, "gift.not_eligible")
            markup = None
        else:
            text = get_message(
                lang, "gift.last_partner_title" if is_last else "gift.title")
            markup = _gift_keyboard(lang, partner_id)
    if reply_to is not None:
        await reply_to.reply(text, reply_markup=markup)
    else:
        await client.send_message(user_id, text, reply_markup=markup)


@Client.on_message(filters.command("gift") & filters.private, group=-5)
async def gift_command(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if user:
        await _show_gifts(client, message.from_user.id, user, reply_to=message)
    message.stop_propagation()


@Client.on_callback_query(filters.regex(r"^gift:menu$"), group=-5)
async def gift_menu(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if user:
        await _show_gifts(client, call.from_user.id, user)
    await call.answer()


@Client.on_callback_query(filters.regex(r"^gift:find$"), group=-5)
async def gift_find(client: Client, call: CallbackQuery):
    await call.answer()
    # Reuse the normal random-match flow via a synthetic /match is complex;
    # point the user at the menu button instead.
    user = await storage.get_user(call.from_user.id)
    lang = (user or {}).get("lang")
    await client.send_message(call.from_user.id,
                              get_message(lang, "gift.find_hint"))


@Client.on_callback_query(filters.regex(r"^gift:buy:"), group=-5)
async def gift_buy(client: Client, call: CallbackQuery):
    _, _, gift_id, partner_id = call.data.split(":")
    gift = GIFTS.get(gift_id)
    user = await storage.get_user(call.from_user.id)
    lang = (user or {}).get("lang")
    if not gift or not user:
        await call.answer(get_message(lang, "gift.not_eligible"),
                          show_alert=True)
        return
    partner_id = int(partner_id)
    # Re-validate target: still current partner or recent last partner.
    target, _is_last = await _gift_target(user)
    partner = await storage.get_user(partner_id)
    if target != partner_id or not partner or not gift_eligible(user, partner):
        await call.answer(get_message(lang, "gift.not_eligible"),
                          show_alert=True)
        return
    link = await client.create_invoice_link(
        title=f"{gift['emoji']} {gift['name']} Gift",
        description="Send an anonymous gift to your chat partner",
        payload=f"gift-{gift_id}-{partner_id}",
        provider_token="",
        start_parameter="gift",
        currency="XTR",
        prices=[LabeledPrice(f"{gift['name']} Gift", gift["price"])],
    )
    await call.answer()
    await client.send_message(
        call.from_user.id,
        get_message(lang, "gift.pay_info").format(
            emoji=gift["emoji"], name=gift["name"], price=gift["price"]),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(get_message(lang, "gift.pay_btn"), url=link)]]))


@Client.on_callback_query(filters.regex(r"^my_gifts$"), group=-5)
async def my_gifts(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    lang = (user or {}).get("lang")
    count = int((user or {}).get("gifts_received") or 0)
    counts = (user or {}).get("gift_counts")
    if isinstance(counts, str):
        import json as _json
        try:
            counts = _json.loads(counts)
        except Exception:
            counts = {}
    top = top_gift(counts)
    top_text = f"{GIFTS[top]['emoji']} {GIFTS[top]['name']}" if top else "—"
    await call.answer()
    await client.send_message(call.from_user.id, get_message(lang, "gift.my_gifts").format(
        count=count, badge=gift_badge(count), top=top_text))
