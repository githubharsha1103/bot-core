import asyncio
from pyrogram import Client, filters
from pyrogram.types import CallbackQuery, Message, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, BotCommandScopeChat
from pyrogram.errors import MessageDeleteForbidden, MessageNotModified
from utils import custom_filters, get_message, storage, database, get_available_languages, get_commands, build_main_keyboard

def settings_message(lang: str, key: str):
    value = get_message(lang, key)
    return get_message("en", key) if value == key else value

def template_data(lang: str, allowforward: int, hidecontent: int):
    allowforward = int(allowforward or 0)
    hidecontent = int(hidecontent or 0)

    msg_settings = get_message(lang, "settings.label").format(
            get_message(lang, f"settings.bool.forward.{allowforward}"),
            get_message(lang, f"settings.bool.hidecontent.{hidecontent}")
        )

    markup = settings_markup(lang, allowforward, hidecontent)

    return msg_settings, markup

def gender_markup(lang: str):
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton(get_message(lang, "signup.sexbtn.male"), callback_data="gender_M"),
            InlineKeyboardButton(get_message(lang, "signup.sexbtn.female"), callback_data="gender_F")
        ],
        [InlineKeyboardButton(settings_message(lang, "settings.buttons.gender.back"), callback_data="gender_back")]
    ])

def settings_markup(lang: str, allowforward: int, hidecontent: int):
    allowforward = int(allowforward or 0)
    hidecontent = int(hidecontent or 0)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(get_message(lang, f"settings.buttons.forward.{int(not allowforward)}"), callback_data="forward")],
        [InlineKeyboardButton(get_message(lang, f"settings.buttons.hidecontent.{int(not hidecontent)}"), callback_data="hidecontent")],
        [InlineKeyboardButton(settings_message(lang, "settings.buttons.gender.labelbtn"), callback_data="gender")],
        [InlineKeyboardButton(get_message(lang, "settings.buttons.lang.labelbtn"), callback_data="lang")],
        [InlineKeyboardButton(settings_message(lang, "vip.btn_filters"), callback_data="vip_filters")]
    ])

def settings_text(lang: str, allowforward: int, hidecontent: int, sex: str):
    text = get_message(lang, "settings.label").format(
        get_message(lang, f"settings.bool.forward.{int(allowforward or 0)}"),
        get_message(lang, f"settings.bool.hidecontent.{int(hidecontent or 0)}")
    )
    gender = get_message(lang, "signup.sexbtn.male" if sex == "M" else "signup.sexbtn.female")
    return f"{text}\n\n{settings_message(lang, 'settings.gender.current').format(gender)}"

@Client.on_message(filters.command("settings") & filters.private & ~custom_filters.status("chatting"))
async def settings(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if user:
        lang = user.get("lang")
        allowforward = user.get("allowforward")
        hidecontent = user.get("hidecontent")
        
        msg_settings = settings_text(lang, allowforward, hidecontent, user.get("sex"))
        markup = settings_markup(lang, allowforward, hidecontent)
        await message.reply(msg_settings, reply_markup=markup)

@Client.on_callback_query(filters.regex(r"^gender(?:_[MF]|_back)?$") & ~custom_filters.status("chatting"))
async def change_gender(client: Client, query: CallbackQuery):
    user_id = query.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        await query.answer()
        return

    lang = user.get("lang") or "en"
    if user.get("status") == "chatting" or user.get("in_chat"):
        await query.answer(settings_message(lang, "settings.gender.busy"), show_alert=True)
        return

    if query.data == "gender":
        await query.answer()
        if query.message and query.message.chat:
            await query.message.edit(
                settings_message(lang, "settings.gender.choose"),
                reply_markup=gender_markup(lang)
            )
        return

    if query.data == "gender_back":
        await query.answer()
        if query.message and query.message.chat:
            await query.message.edit(
                settings_text(lang, user.get("allowforward"), user.get("hidecontent"), user.get("sex")),
                reply_markup=settings_markup(lang, user.get("allowforward"), user.get("hidecontent"))
            )
        return

    new_gender = query.data.split("_", 1)[1]
    if new_gender not in ("M", "F"):
        await query.answer(settings_message(lang, "settings.gender.invalid"), show_alert=True)
        return

    old_gender = user.get("sex")
    if old_gender not in ("M", "F"):
        await query.answer(settings_message(lang, "settings.gender.invalid"), show_alert=True)
        return

    if old_gender != new_gender:
        # Prevent stale queue entries retaining the user's previous gender.
        await asyncio.gather(
            storage.leave_queue(user_id, "M"),
            storage.leave_queue(user_id, "F")
        )
        await database.update_user(user_id, {"sex": new_gender})
        user["sex"] = new_gender
        await storage.set_user(user_id, user)

    await query.answer(settings_message(lang, "settings.gender.updated"))
    if query.message and query.message.chat:
        await query.message.edit(
            settings_text(lang, user.get("allowforward"), user.get("hidecontent"), new_gender),
            reply_markup=settings_markup(lang, user.get("allowforward"), user.get("hidecontent"))
        )

@Client.on_callback_query(filters.regex(r"^(forward|hidecontent)$") & ~custom_filters.status("chatting"))
async def settings_callback(client: Client, query: CallbackQuery):
    await query.answer()
    user = await storage.get_user(query.from_user.id)
    if not user:
        return

    key_map = {
        "forward": "allowforward",
        "hidecontent": "hidecontent"
    }
    
    user_key = key_map[query.data]
    current_val = int(user.get(user_key) or 0)
    new_val = int(not current_val)
    lang = user.get("lang") or "en"
    
    user[user_key] = new_val
    msg_settings = settings_text(lang, user.get("allowforward"), user.get("hidecontent"), user.get("sex"))
    markup = settings_markup(lang, user.get("allowforward"), user.get("hidecontent"))
    
    tasks = [
        storage.set_user(query.from_user.id, user),
        database.update_user(query.from_user.id, {user_key: bool(new_val)})
    ]
    if query.message and query.message.chat:
        tasks.append(query.message.edit(msg_settings, reply_markup=markup))

    await asyncio.gather(*tasks)
    
@Client.on_callback_query(filters.regex(r"^(lang|setlang_[a-z]{2})$") & ~custom_filters.status("chatting"))
async def select_language(client: Client, query: CallbackQuery):
    await query.answer()
    user = await storage.get_user(query.from_user.id)
    if not user:
        return
    
    args = query.data.split("_")
    if len(args) > 1:
        newlang = args[1]
        user["lang"] = newlang
        commands = get_commands(newlang)

        await asyncio.gather(
            storage.set_user(query.from_user.id, user),
            database.update_user(query.from_user.id, {"lang": newlang}),
            client.set_bot_commands(commands, BotCommandScopeChat(query.from_user.id))
        )

        keyboard = await build_main_keyboard(newlang)
        try:
            if query.message and query.message.chat:
                await query.message.delete()
        except MessageDeleteForbidden:
            pass
        await client.send_message(query.from_user.id, get_message(newlang, "settings.buttons.lang.done"), reply_markup=keyboard)
        return
    
    userlang = user.get("lang") or "en"
    buttons = [[]]
    c = 0
    languages = get_available_languages()
    for lang in languages:
        if c % 2 == 0:
            buttons.append([])
        buttons[c // 2].append(InlineKeyboardButton(lang['name'], callback_data=f"setlang_{lang['code']}"))
        c += 1
    
    if query.message and query.message.chat:
        try:
            await query.message.edit(get_message(userlang, "settings.buttons.lang.labeltext"), reply_markup=InlineKeyboardMarkup(buttons))
        except MessageNotModified:
            pass
    return
