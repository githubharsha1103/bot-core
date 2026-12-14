from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, ChatJoinRequest

from utils import get_available_languages, get_message, storage, database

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

def country_keyboard(include_back=True, callback_prefix="country"):
    rows = []
    for index in range(0, 16, 2):
        rows.append([
            InlineKeyboardButton(COUNTRIES[index][0], callback_data=f"{callback_prefix}_{index}"),
            InlineKeyboardButton(COUNTRIES[index + 1][0], callback_data=f"{callback_prefix}_{index + 1}")
        ])
    rows.append([InlineKeyboardButton(COUNTRIES[16][0], callback_data=f"{callback_prefix}_16")])
    if include_back:
        rows.append([InlineKeyboardButton("⬅️ Back", callback_data="regback_age")])
    return InlineKeyboardMarkup(rows)

def age_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data="regback_gender")]])

def language_keyboard(default_lang, include_back=True):
    buttons = []
    languages = get_available_languages()
    for lang in languages:
        row = [InlineKeyboardButton(lang['name'], callback_data=f"lang_{lang['code']}")]
        if lang['code'] == default_lang:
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

@Client.on_message(filters.private & ~filters.bot, group=-5)
async def middleware(client: Client, message: Message):
    if message.from_user: 
        user_id = message.from_user.id
        default_lang = message.from_user.language_code
        datauser = await storage.get_user(user_id)
        if datauser and datauser.get("phase") == "sex":
            datauser["phase"] = "gender"
            await storage.set_user(user_id, datauser)
        elif datauser and datauser.get("phase") == "lang" and not all(datauser.get(key) for key in ("sex", "age", "country")):
            # Resume unfinished drafts created by the previous language-first flow.
            datauser["phase"] = "gender"
            await storage.set_user(user_id, datauser)
        if datauser:
            active_user = datauser.get("active", 0)
            if not active_user:
                await database.update_user(user_id, {"active": True})
                await storage.set_user(user_id, {"active": 1})
        if datauser and datauser.get("collection_phase") == "age" and message.text and not message.text.startswith("/"):
            raw_age = message.text.strip()
            valid_age = raw_age.isascii() and raw_age.isdigit() and len(raw_age) <= 2
            if not valid_age or not 13 <= int(raw_age) <= 80:
                await message.reply("Please enter a valid numeric age from 13 to 80.")
            else:
                age = int(raw_age)
                latest_user = await database.get_user(user_id) or {}
                age_already_set = latest_user.get("age") not in (None, "")
                country_missing = not bool(str(latest_user.get("country") or "").strip())
                collection_phase = "country" if country_missing else ""
                update = {"collection_phase": collection_phase}
                if not age_already_set:
                    update["age"] = age
                    datauser["age"] = age
                else:
                    datauser["age"] = latest_user["age"]
                await database.update_user(user_id, update)
                datauser["collection_phase"] = collection_phase
                await storage.set_user(user_id, datauser)
                if collection_phase == "country":
                    await message.reply(
                        "Thanks! Now please select your country:",
                        reply_markup=country_keyboard(include_back=False, callback_prefix="collect_country")
                    )
                else:
                    await message.reply("Thanks! Your profile information has been updated.")
            message.stop_propagation()
            return
        args = message.text.split() if message.text else []
        if datauser and datauser.get("phase") == "age" and message.text and not message.text.startswith("/"):
            raw_age = message.text.strip()
            valid_age = raw_age.isascii() and raw_age.isdigit() and len(raw_age) <= 2
            if not valid_age or not 13 <= int(raw_age) <= 80:
                await message.reply("Please enter a valid numeric age from 13 to 80.", reply_markup=age_keyboard())
            else:
                datauser["age"] = int(raw_age)
                datauser["phase"] = "country"
                await storage.set_user(user_id, datauser)
                await message.reply(country_prompt(datauser), reply_markup=country_keyboard())
            message.stop_propagation()
            return

        if not datauser or datauser.get("phase"):
            if not datauser:
                if len(args) > 1:
                    datauser = {'phase': 'gender', 'refId': args[1]}
                else:
                    datauser = {'phase': 'gender'}
                await storage.set_user(user_id, datauser)
            phase = datauser.get('phase')
            match phase:
                case 'gender':
                    await message.reply(gender_prompt(), reply_markup=gender_keyboard())

                case 'age':
                    await message.reply(age_prompt(datauser), reply_markup=age_keyboard())

                case 'country':
                    await message.reply(country_prompt(datauser), reply_markup=country_keyboard())

                case 'lang':
                    await message.reply(
                        language_prompt(datauser, default_lang),
                        reply_markup=language_keyboard(default_lang)
                    )

            message.stop_propagation()
        else:
            if datauser.get('ban', {}).get('active'):
                unbanbtn = None
                if datauser.get('ban', {}).get('totals', 0) < 5:
                    unbanbtn = InlineKeyboardMarkup(
                        [
                            [InlineKeyboardButton(get_message(datauser['lang'], 'unban_btn'), callback_data="buy_unban")]
                        ]
                    )
                await message.reply(get_message(datauser['lang'], 'ban_alert'), reply_markup=unbanbtn)
                message.stop_propagation()
                
@Client.on_chat_join_request(group=-5)
async def check_subscription(client: Client, joinchat: ChatJoinRequest):
    user_id = joinchat.from_user.id
    user = await storage.get_user(user_id)
    if user and user.get('subscription', {}).get('active'):
        if user['subscription']['plan'] == 'vip':
            await joinchat.approve()
        else:
            await joinchat.decline()
    else:
        await joinchat.decline()
    joinchat.stop_propagation()
