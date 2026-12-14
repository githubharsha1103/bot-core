import json
from datetime import datetime
import asyncio

from pyrogram import Client, filters
from pyrogram.types import BotCommandScopeChat, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup

from utils import custom_filters, get_available_languages, get_commands, get_message, storage, database, PAYLOAD_USER

COUNTRIES = [
    ("🇺🇸 America", "America"), ("🇮🇳 India", "India"),
    ("🇨🇳 China", "China"), ("🇷🇺 Russia", "Russia"),
    ("🇪🇹 Ethiopia", "Ethiopia"), ("🇮🇩 Indonesia", "Indonesia"),
    ("🇸🇦 Saudi Arabia", "Saudi Arabia"), ("🇮🇷 Iran", "Iran"),
    ("🇬🇧 UK", "UK"), ("🇮🇹 Italy", "Italy"),
    ("🇧🇷 Brazil", "Brazil"), ("🇳🇬 Nigeria", "Nigeria"),
    ("🇲🇾 Malaysia", "Malaysia"), ("🇩🇪 Germany", "Germany"),
    ("🇪🇸 Spain", "Spain"), ("🇫🇷 France", "France"),
    ("🌍 Earth", "Earth")
]

def country_keyboard(include_back=True):
    rows = []
    for index in range(0, 16, 2):
        rows.append([
            InlineKeyboardButton(COUNTRIES[index][0], callback_data=f"country_{index}"),
            InlineKeyboardButton(COUNTRIES[index + 1][0], callback_data=f"country_{index + 1}")
        ])
    rows.append([InlineKeyboardButton(COUNTRIES[16][0], callback_data="country_16")])
    if include_back:
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="regback_age")])
    return InlineKeyboardMarkup(rows)

def age_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="regback_gender")]])

def language_keyboard(default_lang, include_back=True):
    buttons = []
    for lang in get_available_languages():
        row = [InlineKeyboardButton(lang["name"], callback_data=f"lang_{lang['code']}")]
        if lang["code"] == default_lang:
            buttons.insert(0, row)
        else:
            buttons.append(row)
    if include_back:
        buttons.append([InlineKeyboardButton("⬅️ Back", callback_data="regback_country")])
    return InlineKeyboardMarkup(buttons)

def gender_keyboard():
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("ℹ️ Male", callback_data="sex_M"),
        InlineKeyboardButton("ℹ️ Female", callback_data="sex_F")
    ]])

def gender_prompt():
    return "🌷 Welcome to Anonymous Chat!\n\nLet's set up your profile in 4 simple steps.\n\nStep 1/4: Please select your gender:"

def age_prompt(user):
    gender = "Male" if user.get("sex") == "M" else "Female"
    return f"✅ Gender: {gender}\n\n📅 Step 2/4: Enter your age (13-80):"

def country_prompt(user):
    return f"✅ Age set to: {user.get('age')}\n\nStep 3/4: Finally, select your country:"

def language_prompt(user, language):
    return f"✅ Country: {user.get('country')}\n\nStep 4/4: {get_message(language or 'en', 'signup.welcome')}"


@Client.on_callback_query(custom_filters.in_registration() & ~filters.bot)
async def registration(client: Client, call: CallbackQuery):
    data = call.data.split("_", 1)
    action = data[0]
    datauser = await storage.get_user(call.from_user.id)
    if not isinstance(datauser, dict):
        await call.answer()
        return

    phase = datauser.get("phase")
    await call.answer()

    if action == "sex" and phase in ("gender", "sex"):
        gender = data[1] if len(data) > 1 else ""
        if gender not in ("M", "F"):
            return
        datauser["sex"] = gender
        datauser["phase"] = "age"
        await storage.set_user(call.from_user.id, datauser)
        if call.message and call.message.chat:
            await call.message.edit(age_prompt(datauser), reply_markup=age_keyboard())
        return

    if action == "regback" and len(data) > 1:
        target = data[1]
        previous_phase = {"gender": "age", "age": "country", "country": "lang"}
        if target not in previous_phase or phase != previous_phase[target]:
            return
        datauser["phase"] = target
        await storage.set_user(call.from_user.id, datauser)
        if target == "gender":
            prompt, markup = gender_prompt(), gender_keyboard()
        elif target == "age":
            prompt, markup = age_prompt(datauser), age_keyboard()
        else:
            prompt = language_prompt(datauser, call.from_user.language_code)
            markup = country_keyboard()
        if call.message and call.message.chat:
            await call.message.edit(prompt, reply_markup=markup)
        return

    if action == "country" and phase == "country" and len(data) > 1:
        try:
            country_index = int(data[1])
            if not 0 <= country_index < len(COUNTRIES):
                return
            country = COUNTRIES[country_index][1]
        except (ValueError, IndexError):
            return
        datauser["country"] = country
        datauser["phase"] = "lang"
        await storage.set_user(call.from_user.id, datauser)
        language = call.from_user.language_code
        if call.message and call.message.chat:
            await call.message.edit(
                language_prompt(datauser, language),
                reply_markup=language_keyboard(language)
            )
        return

    if action == "lang" and phase == "lang" and len(data) > 1:
        selected_language = data[1]
        if selected_language not in {item["code"] for item in get_available_languages()}:
            return

        if not all(datauser.get(key) for key in ("sex", "age", "country")):
            # An old language-first registration button may still be open.
            datauser["language"] = selected_language
            datauser["phase"] = "gender"
            await storage.set_user(call.from_user.id, datauser)
            if call.message and call.message.chat:
                await call.message.edit(gender_prompt(), reply_markup=gender_keyboard())
            return

        lock_key = f"registration:complete:{call.from_user.id}"
        if not await storage.client.set(lock_key, "1", nx=True, ex=60):
            return

        datauser["lang"] = selected_language
        user_id = call.from_user.id
        new_user = {
            "lang": selected_language,
            "from_state": call.from_user.language_code,
            "sex": datauser.get("sex"),
            "age": int(datauser.get("age")),
            "country": datauser.get("country"),
            "adult": False,
            "joined_at": datetime.now(),
            "allowforward": True,
            "hidecontent": False,
            "subscription": {"active": False, "plan": "free", "expires_at": None},
            "ban": {"active": False, "totals": 0},
            "refId": datauser.get("refId", "tg"),
            "active": True
        }

        existing_user = await database.get_user(user_id)
        if existing_user:
            await database.update_user(user_id, {
                "lang": selected_language,
                "sex": new_user["sex"],
                "age": new_user["age"],
                "country": new_user["country"]
            })
            await storage.client.hdel(f"userdata:{user_id}", "phase", "language")
            await storage.get_user(user_id)
        else:
            await database.add_user(user_id, new_user)
            payload_user = PAYLOAD_USER.copy()
            payload_user.update({
                "lang": selected_language,
                "sex": new_user["sex"],
                "age": new_user["age"],
                "country": new_user["country"],
                "adult": 0,
                "allowforward": 1,
                "hidecontent": 0,
                "ban": json.dumps({"active": False, "totals": 0}),
                "subscription": json.dumps({"active": False, "plan": "free", "expires_at": None}),
                "refId": new_user["refId"],
                "active": 1
            })
            await storage.set_user(user_id, payload_user, with_delete=True)

        commands = get_commands(selected_language)
        keyboard = ReplyKeyboardMarkup(get_message(selected_language, "startbtn"), resize_keyboard=True)
        if call.message and call.message.chat:
            try:
                await call.message.delete()
            except Exception:
                pass
        await asyncio.gather(
            client.set_bot_commands(commands, BotCommandScopeChat(user_id)),
            client.send_message(user_id, get_message(selected_language, "signup.signup_done"), reply_markup=keyboard)
        )
        await storage.client.delete(lock_key)


@Client.on_callback_query(filters.regex(r"^collect_country_"))
async def collect_country(client: Client, call: CallbackQuery):
    user = await storage.get_user(call.from_user.id)
    if not user or user.get("collection_phase") != "country":
        await call.answer("This profile update is no longer active.", show_alert=True)
        return

    try:
        country_index = int(call.data.rsplit("_", 1)[1])
        if not 0 <= country_index < len(COUNTRIES):
            raise ValueError("country index out of range")
        country = COUNTRIES[country_index][1]
    except (ValueError, IndexError):
        await call.answer("Please choose a country from the list.", show_alert=True)
        return

    latest_user = await database.get_user(call.from_user.id) or {}
    update = {"collection_phase": ""}
    if latest_user.get("country") not in (None, ""):
        country = latest_user["country"]
    else:
        update["country"] = country
    await database.update_user(call.from_user.id, update)
    user.update({"country": country, "collection_phase": ""})
    await storage.set_user(call.from_user.id, user)
    await call.answer("Country saved.")
    if call.message and call.message.chat:
        await call.message.edit_text(f"Thanks! Your country has been saved as {country}.")
