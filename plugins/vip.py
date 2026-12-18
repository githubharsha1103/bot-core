"""VIP partner filters UI (age range + country).

Reachable from the /vip page, /settings, and /vipfilters. Non-VIP
users get the upgrade prompt with buy buttons instead of the UI.
Filters are stored on the user (Mongo + Valkey hash); the flat
vip_age_min/vip_age_max/vip_country fields are what the matchmaking
Lua reads.
"""

import json

from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from logic import VIP_AGE_RANGES, normalize_vip_filters, subscription_is_active
from plugins.registration import COUNTRIES
from utils import database, get_message, storage


def _is_vip(user):
    return bool(user) and subscription_is_active(
        user.get("subscription"), required_plan="vip")


def _age_label(lang, age_min, age_max):
    if not age_min:
        return get_message(lang, "vip.filters_any_age")
    return f"{age_min}-{age_max}"


def _gender_label(lang, gender):
    return {"F": "👩 Girl", "M": "👨 Guy"}.get(
        gender, get_message(lang, "vip.filters_any_gender"))

def _filters_text(lang, current):
    return get_message(lang, "vip.filters_title").format(
        age=_age_label(lang, current["age_min"], current["age_max"]),
        country=current["country"] or get_message(lang, "vip.filters_any_country"),
        gender=_gender_label(lang, current.get("gender", "")),
    )


def _filters_markup(lang):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(get_message(lang, "vip.btn_filter_age"),
                              callback_data="vipf_age")],
        [InlineKeyboardButton(get_message(lang, "vip.btn_filter_country"),
                              callback_data="vipf_country")],
        [InlineKeyboardButton(get_message(lang, "vip.btn_filter_gender"),
                              callback_data="vipf_gender")],
        [InlineKeyboardButton(get_message(lang, "vip.btn_filter_clear"),
                              callback_data="vipf_clear")],
        [InlineKeyboardButton(get_message(lang, "subscription.back"),
                              callback_data="vip_back")],
    ])


async def _save_filters(user_id, user, current):
    current = normalize_vip_filters(current)
    fields = {
        "vip_filters": current,
        "vip_age_min": current["age_min"],
        "vip_age_max": current["age_max"],
        "vip_country": current["country"],
        "vip_gender": current.get("gender", ""),
    }
    await database.update_user(user_id, fields)
    await storage.set_user(user_id, {
        **fields, "vip_filters": json.dumps(current)})
    user.update(fields)
    return current


async def _render_filters(message, user, edit=True):
    lang = user.get("lang") or "en"
    current = normalize_vip_filters(user.get("vip_filters"))
    text = _filters_text(lang, current)
    markup = _filters_markup(lang)
    try:
        if edit:
            await message.edit_text(text, reply_markup=markup)
        else:
            await message.reply(text, reply_markup=markup)
    except MessageNotModified:
        pass


async def _upgrade_prompt(message, user, edit=True):
    lang = (user or {}).get("lang") or "en"
    text = get_message(lang, "subscription.upgrade_to_vip")
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(get_message(lang, "subscription.btn_buy_vip"),
                             callback_data="vip_buy")]])
    try:
        if edit:
            await message.edit_text(text, reply_markup=markup)
        else:
            await message.reply(text, reply_markup=markup)
    except MessageNotModified:
        pass


@Client.on_message(filters.command("vipfilters") & filters.private)
async def vip_filters_command(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if user:
        if _is_vip(user):
            await _render_filters(message, user, edit=False)
        else:
            await _upgrade_prompt(message, user, edit=False)
    message.stop_propagation()


@Client.on_callback_query(filters.regex("^vip_filters$"))
async def vip_filters_open(client: Client, call: CallbackQuery):
    await call.answer()
    user = await storage.get_user(call.from_user.id)
    if not user or not call.message or not call.message.chat:
        return
    if _is_vip(user):
        await _render_filters(call.message, user)
    else:
        await _upgrade_prompt(call.message, user)


@Client.on_callback_query(filters.regex(r"^vipf_age(?:_(\d+))?$"))
async def vip_filter_age(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if not user or not call.message or not call.message.chat:
        await call.answer()
        return
    if not _is_vip(user):
        await call.answer()
        await _upgrade_prompt(call.message, user)
        return
    lang = user.get("lang") or "en"
    choice = call.matches[0].group(1)
    if choice is None:
        await call.answer()
        rows = []
        for index, (age_min, age_max) in enumerate(VIP_AGE_RANGES):
            rows.append([InlineKeyboardButton(
                _age_label(lang, age_min, age_max),
                callback_data=f"vipf_age_{index}")])
        rows.append([InlineKeyboardButton(
            get_message(lang, "subscription.back"), callback_data="vip_filters")])
        try:
            await call.message.edit_text(
                get_message(lang, "vip.filters_choose_age"),
                reply_markup=InlineKeyboardMarkup(rows))
        except MessageNotModified:
            pass
        return
    index = int(choice)
    if not 0 <= index < len(VIP_AGE_RANGES):
        await call.answer()
        return
    current = normalize_vip_filters(user.get("vip_filters"))
    current["age_min"], current["age_max"] = VIP_AGE_RANGES[index]
    await _save_filters(call.from_user.id, user, current)
    await call.answer(get_message(lang, "vip.filters_saved"))
    await _render_filters(call.message, user)


@Client.on_callback_query(filters.regex(r"^vipf_country(?:_(\d+|any))?$"))
async def vip_filter_country(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if not user or not call.message or not call.message.chat:
        await call.answer()
        return
    if not _is_vip(user):
        await call.answer()
        await _upgrade_prompt(call.message, user)
        return
    lang = user.get("lang") or "en"
    choice = call.matches[0].group(1)
    if choice is None:
        await call.answer()
        rows = [[InlineKeyboardButton(
            get_message(lang, "vip.filters_any_country"),
            callback_data="vipf_country_any")]]
        for index in range(0, len(COUNTRIES) - 1, 2):
            rows.append([
                InlineKeyboardButton(COUNTRIES[index][0],
                                     callback_data=f"vipf_country_{index}"),
                InlineKeyboardButton(COUNTRIES[index + 1][0],
                                     callback_data=f"vipf_country_{index + 1}"),
            ])
        rows.append([InlineKeyboardButton(
            get_message(lang, "subscription.back"), callback_data="vip_filters")])
        try:
            await call.message.edit_text(
                get_message(lang, "vip.filters_choose_country"),
                reply_markup=InlineKeyboardMarkup(rows))
        except MessageNotModified:
            pass
        return
    current = normalize_vip_filters(user.get("vip_filters"))
    if choice == "any":
        current["country"] = ""
    else:
        index = int(choice)
        if not 0 <= index < len(COUNTRIES):
            await call.answer()
            return
        # "Earth" in the registration list means no country preference.
        current["country"] = "" if COUNTRIES[index][1] == "Earth" \
            else COUNTRIES[index][1]
    await _save_filters(call.from_user.id, user, current)
    await call.answer(get_message(lang, "vip.filters_saved"))
    await _render_filters(call.message, user)


@Client.on_callback_query(filters.regex("^vipf_clear$"))
async def vip_filter_clear(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if not user or not call.message or not call.message.chat:
        await call.answer()
        return
    if not _is_vip(user):
        await call.answer()
        await _upgrade_prompt(call.message, user)
        return
    await _save_filters(call.from_user.id, user,
                        {"age_min": 0, "age_max": 0, "country": "", "gender": ""})
    await call.answer(get_message(user.get("lang") or "en", "vip.filters_saved"))
    await _render_filters(call.message, user)


@Client.on_callback_query(filters.regex(r"^vipf_gender(?:_(any|M|F))?$"))
async def vip_filter_gender(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if not user or not call.message or not call.message.chat:
        await call.answer()
        return
    if not _is_vip(user):
        await call.answer()
        await _upgrade_prompt(call.message, user)
        return
    lang = user.get("lang") or "en"
    choice = call.matches[0].group(1)
    if choice is None:
        await call.answer()
        rows = [
            [InlineKeyboardButton(get_message(lang, "vip.filters_any_gender"),
                                  callback_data="vipf_gender_any")],
            [InlineKeyboardButton("👩 Girl", callback_data="vipf_gender_F"),
             InlineKeyboardButton("👨 Guy", callback_data="vipf_gender_M")],
            [InlineKeyboardButton(get_message(lang, "subscription.back"),
                                  callback_data="vip_filters")],
        ]
        try:
            await call.message.edit_text(
                get_message(lang, "vip.filters_choose_gender"),
                reply_markup=InlineKeyboardMarkup(rows))
        except MessageNotModified:
            pass
        return
    current = normalize_vip_filters(user.get("vip_filters"))
    current["gender"] = "" if choice == "any" else choice
    await _save_filters(call.from_user.id, user, current)
    await call.answer(get_message(lang, "vip.filters_saved"))
    await _render_filters(call.message, user)
