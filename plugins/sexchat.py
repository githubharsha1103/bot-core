from pyrogram import Client, filters
from pyrogram.types import Message, CallbackQuery, ReplyKeyboardMarkup, InlineKeyboardMarkup, InlineKeyboardButton
from pyrogram.errors import QueryIdInvalid

from utils import custom_filters, get_message, storage, CREATORS, INVITE_LINK
from logic import adult_allowed, age_is_adult, subscription_is_active

@Client.on_message(filters.regex("^🔥") & filters.private & filters.text & custom_filters.hot_girls_enabled() & custom_filters.is_adult() & custom_filters.is_premium(True, is_vip=True))
@Client.on_callback_query(filters.regex("^accept$") & custom_filters.hot_girls_enabled())
async def sexchat(client: Client, message: Message | CallbackQuery):
    user = await storage.get_user(message.from_user.id)
    if not user:
        return
    lang = user.get('lang')
    if isinstance(message, CallbackQuery):
        # Accepting the 18+ terms requires stored age >= 18; the
        # self-declared tap alone must never mark a minor as adult.
        if not age_is_adult(user):
            await message.answer(get_message(lang, "sexchat.age_restricted"), show_alert=True)
            if message.message:
                try:
                    await message.message.edit_text(get_message(lang, "sexchat.age_restricted"))
                except Exception:
                    pass
            return
        await message.answer()
        await storage.update_adult(message.from_user.id)
        message = message.message
        if message is None:
            return
        try:
            await message.edit_text(get_message(lang, "sexchat.accepted"))
        except Exception:
            pass
        # The Hot Girls menu is VIP-only: non-VIP users get the upgrade
        # prompt instead of the menu leaking through the accept flow.
        if not subscription_is_active(user.get('subscription'), required_plan="vip"):
            await message.reply(
                get_message(lang, "subscription.upgrade_to_vip"),
                reply_markup=InlineKeyboardMarkup([[
                    InlineKeyboardButton(get_message(lang, "subscription.btn_buy_vip"),
                                         callback_data="vip_buy")]]))
            message.stop_propagation()
            return

    await message.reply_text(get_message(lang, "sexchat.info"), reply_markup=ReplyKeyboardMarkup(get_message(lang, "sexchat.menu_btn"), resize_keyboard=True))
    message.stop_propagation()

@Client.on_message(filters.regex("^👑") & filters.private & filters.text & custom_filters.hot_girls_enabled() & custom_filters.is_adult() & custom_filters.is_premium(True, is_vip=True))
async def sexchat_vip_group(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    btn = InlineKeyboardMarkup([[InlineKeyboardButton(get_message(user.get('lang', 'en'), "sexchat.join_group"), url=INVITE_LINK)]])
    await message.reply(get_message(user.get('lang'), "sexchat.vip_group_info"), reply_markup=btn)
    message.stop_propagation()

@Client.on_message(filters.regex("^❤️‍🔥") & filters.private & filters.text & custom_filters.hot_girls_enabled() & custom_filters.is_adult() & custom_filters.is_premium(True, is_vip=True))
async def sexchat_girls(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    
    c = 0
    buttons = [[]]
    for id_cr, data_creator in CREATORS.items():
        name = data_creator.get("name")
        username = data_creator.get("username")
        if name and username:
            if c % 3 == 0:
                buttons.append([])
            buttons[c // 3].append(InlineKeyboardButton(name, callback_data=f"creator_{id_cr}"))
            c += 1

    await message.reply(get_message(user.get('lang'), "sexchat.girls_intro"), reply_markup=InlineKeyboardMarkup(buttons))
    message.stop_propagation()

@Client.on_callback_query(filters.regex("^creator_") & custom_filters.hot_girls_enabled() & custom_filters.is_premium(True, is_vip=True))
async def creator_callback(client: Client, callback_query: CallbackQuery):
    user = await storage.get_user(callback_query.from_user.id)
    if not adult_allowed(user):
        await callback_query.answer(
            get_message(user.get('lang') if user else 'en', "sexchat.age_restricted"),
            show_alert=True)
        return
    await callback_query.answer()
    id_cr = int(callback_query.data.split("_")[1])
    
    selected_creator = CREATORS.get(id_cr)
    
    if selected_creator:
        name = selected_creator.get("name")
        username = selected_creator.get("username")
        caption = get_message(user.get('lang'), "sexchat.creator_profile").format(name=name)
        
        button = InlineKeyboardMarkup([[]])
        if selected_creator.get("can_chat"):
            button.inline_keyboard[0].append(InlineKeyboardButton(get_message(user.get('lang'), "sexchat.start_chat"), url=f"https://t.me/{username}"))
        if selected_creator.get("album"):
            button.inline_keyboard[0].append(InlineKeyboardButton(get_message(user.get('lang'), "sexchat.album_photo"), callback_data=f"album_{id_cr}"))
        
        await callback_query.edit_message_text(caption, reply_markup=button)

    if callback_query.message:
        callback_query.message.stop_propagation()

@Client.on_callback_query(filters.regex("^album_") & custom_filters.hot_girls_enabled() & custom_filters.is_premium(True, is_vip=True))
async def album_callback(client: Client, callback_query: CallbackQuery):
    try:
        await callback_query.answer()
    except QueryIdInvalid:
        pass
    user = await storage.get_user(callback_query.from_user.id)
    if not adult_allowed(user):
        await callback_query.answer(
            get_message(user.get('lang') if user else 'en', "sexchat.age_restricted"),
            show_alert=True)
        return
    id_cr = int(callback_query.data.split("_")[1])
    selected_creator = CREATORS.get(id_cr)
    if not selected_creator:
        return
    album = selected_creator.get("album_data")
    if album and callback_query.message and callback_query.message.chat:
        await client.copy_media_group(callback_query.message.chat.id, *album, captions=get_message(user.get('lang'), "sexchat.album_info"), protect_content=True)
    elif not album:
        if callback_query.message and callback_query.message.chat:
            await callback_query.edit_message_text(get_message(user.get('lang'), "sexchat.album_not_found"))
    
    if callback_query.message:
        callback_query.message.stop_propagation()
