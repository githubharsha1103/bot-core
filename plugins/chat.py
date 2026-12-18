from pyrogram import Client, filters
from pyrogram.types import Message, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardRemove, ReplyKeyboardMarkup, CallbackQuery, InputMediaPhoto
from pyrogram.errors import UserIsBlocked, PeerIdInvalid, InputUserDeactivated, MessageNotModified, MessageIdInvalid, QueryIdInvalid
from PIL import Image, ImageDraw, ImageFont

from utils import get_message, storage, custom_filters, database, ChatQueue, build_main_keyboard
from logic import (
    GIFTS,
    RECONNECT_COOLDOWN_SECONDS,
    gift_badge,
    top_gift,
    RECONNECT_TTL_SECONDS,
    WAIT_NOTICE_SECONDS,
    normalize_vip_filters,
    partner_info,
    reconnect_eligibility,
    report_target,
    subscription_is_active,
    vip_filters_active,
)
import asyncio
import re, random, io, time, json

chat_queue = ChatQueue()

# Precompiled regex for link/username detection (more efficient)
# Catches: http(s)://, www., t.me/, @username, and any word.tld pattern (tld = 2-6 chars)
LINK_PATTERN = re.compile(
    r"(?:https?://|www\.|t\.me/|telegram\.me/|@\w+|[a-zA-Z0-9][a-zA-Z0-9-]*\.[a-zA-Z]{2,6})\S*",
    re.IGNORECASE
)
BOT_PATTERN = re.compile(r"\b\w*bot\w*\b", re.IGNORECASE)

async def try_send(client, chat_id, text, reply_markup=None):
    try:
        await client.send_message(chat_id, text, reply_markup=reply_markup)
    except (UserIsBlocked, PeerIdInvalid, InputUserDeactivated):
        pass
async def _wait_notice(client, user_id, sex, queued_at, premium_gender,
                       filters_active=False):
    """After a wait with no match, reassure the user and offer fallbacks
    instead of leaving them on a silent waiting screen. A VIP whose
    age/country filters may be too narrow can drop them for this
    search instead of waiting forever."""
    await asyncio.sleep(WAIT_NOTICE_SECONDS)
    try:
        user = await storage.get_user(user_id)
        if not user or user.get("status") != "chatting" or user.get("in_chat"):
            return
        current = await storage.queue_queued_at(user_id, sex)
        if current is None or abs(current - queued_at) > 5:
            return  # matched, cancelled, or a newer search superseded this one
        lang = user.get("lang")
        rows = []
        if filters_active:
            rows.append([InlineKeyboardButton(
                get_message(lang, "vip.btn_no_filter_fallback"),
                callback_data="fallback_nofilter")])
        if premium_gender:
            rows.append([InlineKeyboardButton(
                get_message(lang, "chat.btn_random_fallback"),
                callback_data="fallback_random")])
        markup = InlineKeyboardMarkup(rows) if rows else None
        await try_send(client, user_id, get_message(lang, "chat.still_waiting"),
                       reply_markup=markup)
    except Exception:
        pass

def _is_vip(user):
    return bool(user) and subscription_is_active(
        user.get("subscription"), required_plan="vip")

def _is_paid(user):
    return bool(user) and subscription_is_active(user.get("subscription"))

def _match_text(viewer, partner):
    """Match message for one side: VIP badge when the partner is VIP,
    gender for paid viewers, and partner age/country for VIP viewers."""
    lang = viewer.get("lang")
    paid = subscription_is_active(viewer.get("subscription"))
    text = get_message(lang, "chat.match_found").format(
        partner.get("sex") if paid else get_message(lang, "chat.label_gender"))
    if _is_vip(partner):
        text = get_message(lang, "vip_label") + text
    count = int(partner.get("gifts_received") or 0)
    text += "\n" + get_message(lang, "gift.match_line").format(
        count=count, badge=gift_badge(count))
    counts = partner.get("gift_counts")
    if isinstance(counts, str):
        try:
            counts = json.loads(counts)
        except Exception:
            counts = {}
    top = top_gift(counts)
    if top:
        text += "\n" + get_message(lang, "gift.top_line").format(
            emoji=GIFTS[top]["emoji"], name=GIFTS[top]["name"])
    if _is_vip(viewer):
        info = partner_info(partner)
        unknown = get_message(lang, "vip.unknown")
        text += "\n" + get_message(lang, "vip.partner_info").format(
            gender=info["gender"] or unknown,
            age=info["age"] if info["age"] is not None else unknown,
            country=info["country"] or unknown)
    return text

async def _send_match_messages(client, user_id, userdata, partner_id, partner_data):
    # Dead-chat clock starts at match time (covers reconnect too).
    await storage.start_chat_activity(user_id, partner_id)
    def _gift_markup(viewer):
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(get_message(viewer.get("lang"), "gift.btn_send"),
                                 callback_data="gift:menu")]])
    await asyncio.gather(
        try_send(client, user_id, _match_text(userdata, partner_data),
                 reply_markup=_gift_markup(userdata)),
        try_send(client, partner_id, _match_text(partner_data, userdata),
                 reply_markup=_gift_markup(partner_data))
    )

async def matchmaking(user_id, userdata, to_sex: str, client: Client,
                      premium=False, use_filters=True, _retry=False):
    from_sex = userdata.get("sex")
    if not from_sex:
        await storage.set_user(user_id, {"status": "standby"})
        return None
    user_lang = userdata.get("lang")
    QUEUE_KEY = f"queue2:{from_sex}:{to_sex}"
    is_vip = _is_vip(userdata)
    # VIP includes Premium gender search; filters only for VIP.
    filters = normalize_vip_filters(userdata.get("vip_filters")) \
        if is_vip and use_filters else None
    # VIP gender filter: a random search becomes a gender search.
    if filters and filters.get("gender") and to_sex == "A":
        to_sex = filters["gender"]
        premium = True
        QUEUE_KEY = f"queue2:{from_sex}:{to_sex}"
    await storage.set_user(user_id, {"search_want": to_sex}, chat=True)

    result = await storage.search_partner(
        QUEUE_KEY, user_id, from_sex, to_sex, int(premium),
        vip=is_vip, filters=filters,
        age=userdata.get("age"), country=userdata.get("country"),
        paid=subscription_is_active(userdata.get("subscription")))
    if not result:
        return None
    status_user = subscription_is_active(userdata.get('subscription'))

    if result[0] == "WAITING":
        queued_at = await storage.queue_queued_at(user_id, from_sex)
        if queued_at is not None:
            asyncio.create_task(_wait_notice(
                client, user_id, from_sex, queued_at, bool(premium),
                filters_active=bool(filters and vip_filters_active(filters))))
        return result

    if result[0] == "MATCH":
        partner_id = int(result[1])
        partner_data = None
        if partner_id != user_id:
            partner_data = await storage.get_user(partner_id)
        if not partner_data:
            # Stale queue entry (offline/deleted partner, or self-match):
            # clear the half-made chat instead of stranding both users,
            # then search once more.
            await asyncio.gather(
                storage.set_user(user_id, {"in_chat": 0}),
                storage.set_user(partner_id, {"in_chat": 0}),
            )
            if not _retry:
                return await matchmaking(user_id, userdata, to_sex, client,
                                         premium, use_filters=use_filters,
                                         _retry=True)
            await storage.set_user(user_id, {"status": "standby"})
            keyboard = await build_main_keyboard(user_lang)
            await try_send(client, user_id,
                           get_message(user_lang, "chat.stopped.partner"),
                           reply_markup=keyboard)
            return None

        if not status_user:
            captcha_count = userdata.get('captcha', 0)
            await storage.set_user(user_id, {'captcha': int(captcha_count) + 1}, chat=True)
        partner_subscribed = subscription_is_active(partner_data.get('subscription'))
        if not partner_subscribed:
            captcha_count = partner_data.get('captcha', 0)
            await storage.set_user(partner_id, {'captcha': int(captcha_count) + 1}, chat=True)

        await _send_match_messages(client, user_id, userdata,
                                   partner_id, partner_data)

    return result

@Client.on_callback_query(filters.regex("^fallback_random$"))
async def fallback_random(client: Client, call: CallbackQuery):
    user_id = call.from_user.id
    user = await storage.get_user(user_id)
    await call.answer()
    if not user or user.get("in_chat"):
        return
    await storage.leave_queue(user_id, user.get("sex"))
    await storage.set_user(user_id, {"status": "chatting"}, chat=True)
    await try_send(client, user_id, get_message(user.get("lang"), "chat.waiting_match"))
    await matchmaking(user_id, user, 'A', client)

@Client.on_callback_query(filters.regex("^fallback_nofilter$"))
async def fallback_nofilter(client: Client, call: CallbackQuery):
    """VIP drops age/country filters for this search only; the saved
    filters stay untouched for the next search."""
    user_id = call.from_user.id
    user = await storage.get_user(user_id)
    await call.answer()
    if not user or user.get("in_chat") or not _is_vip(user):
        return
    to_sex = user.get("search_want") or 'A'
    if to_sex not in ("A", "M", "F"):
        to_sex = 'A'
    await storage.leave_queue(user_id, user.get("sex"))
    await storage.set_user(user_id, {"status": "chatting"}, chat=True)
    await try_send(client, user_id, get_message(user.get("lang"), "chat.waiting_match"))
    await matchmaking(user_id, user, to_sex, client,
                      premium=to_sex in ("M", "F"), use_filters=False)

async def gen_captcha():
    # 1. Genera operazione
    a = random.randint(10, 50)
    nums = [a]
    while len(nums) < 4:
        b = random.randint(10, 50)
        if b not in nums:
            nums.append(b)
    
    random.shuffle(nums)
    text = str(a)
    
    # 2. Crea immagine (sfondo bianco)
    W, H = 200, 200
    img = Image.new('RGB', (W, H), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    
    # 3. Aggiungi rumore
    # Linee
    for _ in range(20):
        x1 = random.randint(0, W)
        y1 = random.randint(0, H)
        x2 = random.randint(0, W)
        y2 = random.randint(0, H)
        draw.line([(x1, y1), (x2, y2)], fill=(200, 200, 200), width=2)
    
    # Cerchi/Ellissi per disturbo maggiore
    for _ in range(10):
        x1 = random.randint(0, W - 40)
        y1 = random.randint(0, H - 40)
        draw.ellipse([x1, y1, x1 + random.randint(10, 50), y1 + random.randint(10, 50)], outline=(180, 180, 180), width=2)

    # Punti
    for _ in range(100):
        xy = (random.randint(0, W), random.randint(0, H))
        draw.point(xy, fill=(150, 150, 150))

    try:
        # Tenta di caricare un font di sistema affidabile
        font = ImageFont.truetype("/usr/share/fonts/TTF/DejaVuSans-Bold.ttf", 100)
    except IOError:
        try:
            # Fallback generico
            font = ImageFont.truetype("arial.ttf", 100)
        except IOError:
            # Fallback estremo: load_default potrebbe non supportare size su vecchie versioni di PIL
            # Ma proviamo a passare size se supportato, altrimenti default piccolo
            try:
                font = ImageFont.load_default(size=100)
            except TypeError:
                font = ImageFont.load_default()
    
    # 4. Scrivi il testo (nero) centrato
    # anchor="mm" centra il testo verticalmente e orizzontalmente rispetto alle coordinate fornite
    draw.text((W/2, H/2), text, fill=(0, 0, 0), font=font, anchor="mm")
    
    # Salva in buffer
    bio = io.BytesIO()
    img.save(bio, 'JPEG')
    bio.seek(0)

    
    btns = [[]]
    c = 0
    for num in nums:
        if c % 2 == 0 and c > 0:
            btns.append([])
        
        btns[c // 2].append(InlineKeyboardButton(str(num), callback_data=f"captcha:{num}"))
        c += 1

    markup = InlineKeyboardMarkup(btns)
    return bio, a, markup

@Client.on_message((filters.regex("^[🎲👩👨]") | filters.command("match")) & filters.text & filters.private & custom_filters.status("chatting"), group=-6)
async def already_searching(client: Client, message: Message):
    """Find buttons while already searching used to be silently ignored,
    which looks like a dead bot (paid searches never time out). Reply
    with the still-searching notice instead. In an active chat, let the
    message relay to the partner as normal text."""
    user = await storage.get_user(message.from_user.id)
    if not user or user.get("in_chat"):
        return
    await message.reply(get_message(user.get("lang"), "chat.still_waiting"))
    message.stop_propagation()

@Client.on_message((filters.regex("^🎲") | filters.command("match")) & filters.text & filters.private & ~custom_filters.status("chatting"))
async def basic_chat(client: Client, message: Message):
    user_id = message.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        return
    user_lang = user.get("lang")
    check_sub = subscription_is_active(user.get("subscription"))
    get_captcha = user.get("captcha")
    if get_captcha and not check_sub:
        if int(get_captcha) >= 30:
            captcha, captcha_text, markup = await gen_captcha()
            await storage.set_user(user_id, {"captcha_sol": captcha_text})
            await message.reply_photo(captcha, caption=get_message(user_lang, "captcha.go"), reply_markup=markup)
            message.stop_propagation()
            return

    await try_send(client, user_id, get_message(user_lang, "chat.waiting_match"))
    await storage.set_user(user_id, {"status": "chatting"}, chat=True)
    await matchmaking(user_id, user, 'A', client)
    message.stop_propagation()

@Client.on_message(filters.regex("^[👩👨]") & filters.text & filters.private & ~custom_filters.status("chatting") & custom_filters.is_premium(True))
async def premium_chat(client: Client, message: Message):
    user_id = message.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        return
    user_lang = user.get("lang")

    await message.reply(get_message(user_lang, "chat.waiting_match"))
    to_sex = "F" if message.text.startswith("👩") else "M"
    await storage.set_user(user_id, {"status": "chatting"}, chat=True)
    await matchmaking(user_id, user, to_sex, client, True)

@Client.on_callback_query(filters.regex(r"^captcha:(\d+)"))
async def check_captcha(client: Client, callback_query: CallbackQuery):
    user_id = callback_query.from_user.id
    clicked = int(callback_query.matches[0].group(1))
    msg = callback_query.message
    if msg is None or msg.chat is None:
        try:
            await callback_query.answer()
        except QueryIdInvalid:
            pass
        return
    
    user = await storage.get_user(user_id)
    if not user:
        return
        
    correct_sol = user.get("captcha_sol")
    
    if not correct_sol:
        # Expired or error, regenerate
        try:
            await callback_query.answer()
        except QueryIdInvalid:
            pass
        bio, sol, markup = await gen_captcha()
        await storage.set_user(user_id, {"captcha_sol": str(sol)})
        try:
            await callback_query.message.edit_media(
                media=InputMediaPhoto(bio, caption=get_message(user.get("lang"), "captcha.expired")),
                reply_markup=markup
            )
        except (MessageNotModified, MessageIdInvalid):
            pass
        return

    if clicked == int(correct_sol):
        try:
            await callback_query.answer()
        except QueryIdInvalid:
            pass
        if msg:
            try:
                await msg.delete()
            except Exception:
                pass
        user_lang = user.get("lang")
        await try_send(client, user_id, get_message(user_lang, "chat.waiting_match"))
        user['captcha'] = 0
        await asyncio.gather(
            storage.set_user(user_id, {"status": "chatting", "captcha_sol": 0, "captcha": 0}),
            matchmaking(user_id, user, 'A', client)
        )
    else:
        try:
            await callback_query.answer(get_message(user.get("lang"), "captcha.failed"), show_alert=True)
        except QueryIdInvalid:
            pass
        # Regenerate
        bio, sol, markup = await gen_captcha()
        await storage.set_user(user_id, {"captcha_sol": str(sol)})
        try:
            await callback_query.message.edit_media(
                media=InputMediaPhoto(bio, caption=get_message(user.get("lang"), "captcha.go")),
                reply_markup=markup
            )
        except (MessageNotModified, MessageIdInvalid):
            pass
  
    if msg:
        msg.stop_propagation()

@Client.on_message(filters.command("stop") & filters.private & custom_filters.status("chatting") & ~custom_filters.in_chat())
async def stop_search(client: Client, message: Message):
    user_id = message.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        return
    
    keyboard = await build_main_keyboard(user.get("lang"))
    await asyncio.gather(
        storage.leave_queue(user_id, user.get("sex")),
        storage.set_user(user_id, {"status": "standby"}),
        try_send(client, user_id, get_message(user.get("lang"), "chat.stopped.search"), reply_markup=keyboard)
    )
    message.stop_propagation()

# CHAT WORKER
@Client.on_message(~filters.bot & custom_filters.in_chat() & filters.private, group=-4)
async def chatmessage(client: Client, message: Message):
    user_id = message.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        return

    in_chat_value = user.get("in_chat")
    if not in_chat_value:
        return
    user_chat = int(in_chat_value)
    user_chat_data = await storage.get_user(user_chat)
    
    if not user_chat_data:
        await storage.set_user(user_id, {"status": "standby", "in_chat": 0, "last_partner": 0})
        await message.reply(get_message(user.get("lang"), "chat.stopped.partner"))
        return

    #await storage.refresh_chat_session(user_id, user_chat)
    
    if message.text:
        match message.text.lower():
            case "/stop":
                user_chat_lang = user_chat_data.get("lang")
                user_keyboard, partner_keyboard = await asyncio.gather(
                    build_main_keyboard(user.get("lang")),
                    build_main_keyboard(user_chat_lang)
                )
                await asyncio.gather(
                    storage.clear_chat_activity(user_id, user_chat),
                    storage.set_user(user_id, {"status": "standby", "in_chat": 0, "last_partner": user_chat, "last_chat_ended_at": int(time.time())}),
                    storage.set_user(user_chat, {"status": "standby", "in_chat": 0, "last_partner": user_id, "last_chat_ended_at": int(time.time())}),
                    try_send(client, user_id, get_message(user.get("lang"), "chat.stopped.you"), reply_markup=user_keyboard),
                    try_send(client, user_chat, get_message(user_chat_lang, "chat.stopped.partner"), reply_markup=partner_keyboard)
                )
                # Premium/VIP users can ask to reconnect with this partner.
                for vip_id, vip_user in ((user_id, user), (user_chat, user_chat_data)):
                    if _is_paid(vip_user):
                        await try_send(
                            client, vip_id,
                            get_message(vip_user.get("lang"), "vip.reconnect_offer"),
                            reply_markup=InlineKeyboardMarkup([[
                                InlineKeyboardButton(
                                    get_message(vip_user.get("lang"), "vip.btn_reconnect"),
                                    callback_data="reconnect_last")]]))
                message.stop_propagation()
            case '/link':
                user_chat_lang = user_chat_data.get("lang")

                last_send = user.get("last_send")
                if last_send and int(time.time()) - int(last_send) < 60:
                    await try_send(client, user_id, get_message(user.get("lang"), "chat.delaylink"))
                    message.stop_propagation()
                    return

                if message.from_user.username:
                    button_share = InlineKeyboardMarkup([[InlineKeyboardButton(get_message(user_chat_lang, "chat.btnshareprofile"), url=f"https://t.me/{message.from_user.username}")]])
                    await message.reply(get_message(user.get("lang"), "chat.linksent"))
                    await try_send(client, user_chat, get_message(user_chat_lang, "chat.partnertext"), reply_markup=button_share)
                    await storage.set_user(user_id, {"last_send": int(time.time())})
                else:
                    await message.reply(get_message(user.get("lang"), "chat.nolinksent"))
                message.stop_propagation()
                

    # Check for links, usernames, or "bot" words
    text_to_check = message.text or message.caption or ""
    if LINK_PATTERN.search(text_to_check):
        await message.reply(get_message(user.get("lang"), "chat.no_links"))
        message.stop_propagation()
    elif BOT_PATTERN.search(text_to_check) and len(text_to_check) >= 5:
        message.stop_propagation()

    # Any relayed message resets the dead-chat inactivity clock.
    await storage.touch_chat_activity(user_id, user_chat)
    await chat_queue.add_message(user_chat, {
        'message': message, 
        'allowforward': not bool(user.get('allowforward')),
        'hidecontent': bool(user_chat_data.get('hidecontent'))
    })
    message.stop_propagation()

@Client.on_message(filters.command("link") & filters.private)
async def link_outside_chat(client: Client, message: Message):
    # In-chat /link is handled by the relay above (group -4, which stops
    # propagation); reaching here means there is no current partner.
    user = await storage.get_user(message.from_user.id)
    lang = user.get("lang") if user else "en"
    await message.reply(get_message(lang, "chat.link_no_partner"))
    message.stop_propagation()

@Client.on_message(filters.command("report") & filters.private)
async def report_user_command(client: Client, message: Message):
    user_id = message.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        return
    lang = user.get("lang")

    # Current partner first; last partner only once the chat has ended.
    target_id = report_target(user, user_id)

    if target_id == 0:
        await message.reply(get_message(lang, "report.no_user"))
        message.stop_propagation()
        return

    reasons = get_message(lang, "report.reason")
    if not isinstance(reasons, dict):
        reasons = get_message("en", "report.reason")
    keyboard = []
    for key, label in reasons.items():
        keyboard.append([InlineKeyboardButton(label, callback_data=f"send_report_{target_id}_{key}")])
    keyboard.append([InlineKeyboardButton(get_message(lang, "report.cancel_btn"), callback_data="report_cancel")])

    await message.reply(
        get_message(lang, "report.text"),
        reply_markup=InlineKeyboardMarkup(keyboard)
    )
    message.stop_propagation()

@Client.on_callback_query(filters.regex("^report_cancel$"))
async def report_cancel(client: Client, callback_query: CallbackQuery):
    user = await storage.get_user(callback_query.from_user.id)
    lang = user.get("lang") if user else "en"
    await callback_query.answer()
    if callback_query.message and callback_query.message.chat:
        try:
            await callback_query.message.edit_text(get_message(lang, "report.cancelled"))
        except MessageNotModified:
            pass

@Client.on_callback_query(filters.regex(r"^send_report_(\d+)_(.+)"))
async def confirm_report(client: Client, callback_query: CallbackQuery):
    target_id = int(callback_query.matches[0].group(1))
    reason_key = callback_query.matches[0].group(2)
    user_id = callback_query.from_user.id
    user = await storage.get_user(user_id)
    if not user:
        await callback_query.answer()
        return
    lang = user.get("lang")

    valid_reasons = get_message("en", "report.reason")
    if reason_key not in valid_reasons or target_id != report_target(user, user_id):
        await callback_query.answer(get_message(lang, "report.no_user"), show_alert=True)
        return

    inserted = await database.report_user(user_id, target_id, reason_key)
    if inserted is None:
        await callback_query.answer(get_message(lang, "report.already"), show_alert=True)
        return

    await callback_query.answer()
    # Only clear last_partner when reporting after the chat ended; an
    # in-chat report must not break the current chat state.
    if not user.get("in_chat"):
        await storage.set_user(user_id, {"last_partner": 0})

    if callback_query.message and callback_query.message.chat:
        try:
            await callback_query.message.edit_text(
                get_message(lang, "report.success")
            )
        except MessageNotModified:
            pass

# --- VIP reconnect with last partner -------------------------------------
# Consent model: a partner who is actively searching is matched
# directly; an idle partner gets an accept/decline request that
# expires. One pending request per user, a cooldown per pair, and a
# report in either direction blocks reconnect entirely.

async def _start_reconnected_chat(client, requester_id, requester,
                                  partner_id, partner):
    await asyncio.gather(
        storage.leave_queue(requester_id, requester.get("sex")),
        storage.leave_queue(partner_id, partner.get("sex")),
    )
    await asyncio.gather(
        storage.set_user(requester_id,
                         {"status": "chatting", "in_chat": partner_id}, chat=True),
        storage.set_user(partner_id,
                         {"status": "chatting", "in_chat": requester_id}, chat=True),
    )
    await _send_match_messages(client, requester_id, requester,
                               partner_id, partner)

async def _request_reconnect(client, user_id, user):
    lang = user.get("lang")
    if not _is_paid(user):
        await try_send(
            client, user_id, get_message(lang, "vip.reconnect_paid_only"),
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton(
                    get_message(lang, "subscription.btn_buy"),
                    callback_data="premium_buy")]]))
        return
    try:
        partner_id = int(user.get("last_partner") or 0)
    except (TypeError, ValueError):
        partner_id = 0
    partner = await storage.get_user(partner_id) if partner_id else None

    pending = bool(await storage.client.get(f"reconnect:from:{user_id}"))
    cooldown = bool(partner_id and await storage.client.get(
        f"reconnect:cool:{user_id}:{partner_id}"))
    reported = False
    if partner_id:
        reported = await database.has_reported(partner_id, user_id) or \
            await database.has_reported(user_id, partner_id)

    ok, reason = reconnect_eligibility(
        user, partner, reported_either=reported,
        cooldown=cooldown, pending=pending)
    if not ok:
        key = {
            "not_paid": "vip.reconnect_paid_only",
            "in_chat": "vip.reconnect_in_chat",
            "no_partner": "vip.reconnect_no_partner",
            "pending": "vip.reconnect_pending",
            "cooldown": "vip.reconnect_cooldown",
        }.get(reason, "vip.reconnect_unavailable")
        await try_send(client, user_id, get_message(lang, key))
        return

    # Partner is actively searching: that is consent to chat, match now.
    if partner.get("status") == "chatting" and \
            await storage.queue_queued_at(partner_id, partner.get("sex")) is not None:
        await _start_reconnected_chat(client, user_id, user, partner_id, partner)
        return

    # Idle partner: one pending request, expiring, with pair cooldown.
    if not await storage.client.set(
            f"reconnect:from:{user_id}", partner_id,
            nx=True, ex=RECONNECT_TTL_SECONDS):
        await try_send(client, user_id, get_message(lang, "vip.reconnect_pending"))
        return
    if not await storage.client.set(
            f"reconnect:to:{partner_id}", user_id,
            nx=True, ex=RECONNECT_TTL_SECONDS):
        await storage.client.delete(f"reconnect:from:{user_id}")
        await try_send(client, user_id, get_message(lang, "vip.reconnect_unavailable"))
        return
    await storage.client.set(
        f"reconnect:cool:{user_id}:{partner_id}", "1",
        ex=RECONNECT_COOLDOWN_SECONDS)

    partner_lang = partner.get("lang")
    await try_send(
        client, partner_id, get_message(partner_lang, "vip.reconnect_request"),
        reply_markup=InlineKeyboardMarkup([[
            InlineKeyboardButton(
                get_message(partner_lang, "vip.btn_reconnect_accept"),
                callback_data=f"reconnect_accept_{user_id}"),
            InlineKeyboardButton(
                get_message(partner_lang, "vip.btn_reconnect_decline"),
                callback_data=f"reconnect_decline_{user_id}"),
        ]]))
    await try_send(client, user_id, get_message(lang, "vip.reconnect_sent"))

@Client.on_message(filters.command("reconnect") & filters.private)
async def reconnect_command(client: Client, message: Message):
    user = await storage.get_user(message.from_user.id)
    if user:
        await _request_reconnect(client, message.from_user.id, user)
    message.stop_propagation()

@Client.on_callback_query(filters.regex("^reconnect_last$"))
async def reconnect_last(client: Client, call: CallbackQuery):
    await call.answer()
    user = await storage.get_user(call.from_user.id)
    if user:
        await _request_reconnect(client, call.from_user.id, user)

async def _clear_reconnect(requester_id, partner_id):
    await storage.client.delete(
        f"reconnect:from:{requester_id}", f"reconnect:to:{partner_id}")

@Client.on_callback_query(filters.regex(r"^reconnect_(accept|decline)_(\d+)$"))
async def reconnect_answer(client: Client, call: CallbackQuery):
    action = call.matches[0].group(1)
    requester_id = int(call.matches[0].group(2))
    partner_id = call.from_user.id
    partner = await storage.get_user(partner_id)
    lang = partner.get("lang") if partner else "en"
    await call.answer()

    pending_from = await storage.client.get(f"reconnect:to:{partner_id}")
    if pending_from is None or int(pending_from) != requester_id:
        if call.message and call.message.chat:
            try:
                await call.message.edit_text(
                    get_message(lang, "vip.reconnect_expired"))
            except MessageNotModified:
                pass
        return
    await _clear_reconnect(requester_id, partner_id)

    requester = await storage.get_user(requester_id)
    if action == "decline" or not requester or not partner \
            or requester.get("in_chat") or partner.get("in_chat") \
            or not _is_paid(requester):
        if requester:
            await try_send(client, requester_id, get_message(
                requester.get("lang"), "vip.reconnect_declined"))
        if call.message and call.message.chat:
            try:
                await call.message.edit_text(
                    get_message(lang, "vip.reconnect_declined_self"))
            except MessageNotModified:
                pass
        return

    if call.message and call.message.chat:
        try:
            await call.message.edit_text(
                get_message(lang, "vip.reconnect_accepted"))
        except MessageNotModified:
            pass
    await _start_reconnected_chat(client, requester_id, requester,
                                  partner_id, partner)
