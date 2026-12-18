import asyncio
import logging
import time
from utils import storage, database, get_message, GROUP_ID, build_main_keyboard
from logic import (
    DEAD_CHAT_SECONDS,
    dead_chat_action,
    normalize_vip_filters,
    partner_info,
    subscription_expiry,
    subscription_is_active,
)
from datetime import datetime, timezone
from pyrogram.enums import ChatMemberStatus
from pyrogram import Client
from pyrogram.errors import UserNotParticipant, InputUserDeactivated, UserIsBlocked, PeerIdInvalid
from pyrogram.types import ReplyKeyboardRemove

async def check_subscriptions(client: Client):
    logging.info("Starting subscription check task")
    while True:
        try:
            expired_users = await storage.get_expired_subscriptions()
            if expired_users:
                logging.info(f"Found {len(expired_users)} expired subscriptions")
                
            for user_id in expired_users:
                user_id = int(user_id)
                
                # Get user data first to know language
                user_data = await storage.get_user(user_id)

                # A renewal after this entry was queued moves the real
                # expiry forward; never expire a still-valid subscription.
                if user_data and subscription_is_active(user_data.get('subscription')):
                    expiry = subscription_expiry(user_data.get('subscription'))
                    if expiry:
                        await storage.add_subscription(user_id, expiry.timestamp())
                    continue

                # Update DB
                await database.update_user(user_id, {"subscription.active": False})
                
                # Update Cache
                if user_data and isinstance(user_data.get('subscription'), dict):
                    user_data['subscription']['active'] = False
                    await storage.set_user(user_id, user_data)
                
                # Remove from ZSET
                await storage.remove_subscription(user_id)

                # Remove from group (ban + unban to kick without permanently blacklisting)
                try:
                    get_user = await client.get_chat_member(GROUP_ID, user_id)
                    if get_user and get_user.status == ChatMemberStatus.MEMBER:
                        await client.ban_chat_member(GROUP_ID, user_id)
                        await client.unban_chat_member(GROUP_ID, user_id)
                except UserNotParticipant:
                    logging.debug(f"User {user_id} already left the group")
                except Exception as e:
                    logging.error(f"Failed to remove user {user_id} from group: {e}")
                
                # Notify user
                try:
                    lang = user_data.get('lang') if user_data else 'en'
                    await client.send_message(user_id, get_message(lang, "subscription.expired"))
                except (InputUserDeactivated, UserIsBlocked) as e:
                    logging.debug(f"Cannot notify user {user_id}: {e}")
                except Exception as e:
                    logging.error(f"Failed to notify user {user_id} of expiration: {e}")
                    
        except Exception as e:
            logging.error(f"Error in subscription check: {e}")
        
        await asyncio.sleep(60)


async def flush_feedback():
    """Flush pending feedback from Redis to MongoDB every 5 minutes."""
    logging.info("Starting feedback flush task (interval: 5 minutes)")
    while True:
        await asyncio.sleep(300)  # 5 minutes
        try:
            pending, count = await storage.get_pending_feedback()
            if pending:
                result = await database.bulk_insert_feedback(pending)
                await storage.clear_pending_feedback(count)
                logging.info(f"Feedback flush: {result['inserted']}/{result['total']} entries persisted")
        except Exception as e:
            logging.error(f"Feedback flush error: {e}")


async def _notify(client, user_id, text, reply_markup=None):
    try:
        await client.send_message(user_id, text, reply_markup=reply_markup)
    except (InputUserDeactivated, UserIsBlocked, PeerIdInvalid):
        pass
    except Exception as e:
        logging.debug(f"Dead-chat notify failed for {user_id}: {e}")


async def _end_dead_chat(client, a_id, b_id, a_user, b_user, action):
    """End one dead chat. Inactivity: both standby + menu. Requeue:
    silent side standby + menu, active side back into search with the
    same want/filters and paid no-timeout tier."""
    users = {a_id: a_user, b_id: b_user}
    requeue_id = None
    if action == "requeue_a":
        requeue_id = a_id
    elif action == "requeue_b":
        requeue_id = b_id

    for uid, user in users.items():
        await storage.set_user(uid, {
            "status": "standby", "in_chat": 0,
            "last_partner": b_id if uid == a_id else a_id,
            "last_chat_ended_at": int(time.time())})
    await storage.clear_chat_activity(a_id, b_id)

    for uid, user in users.items():
        if uid == requeue_id:
            continue
        lang = (user or {}).get("lang")
        await _notify(client, uid,
                      get_message(lang, "chat.inactivity_ended"),
                      reply_markup=await build_main_keyboard(lang))

    if requeue_id is None:
        return
    user = users[requeue_id] or {}
    lang = user.get("lang")
    sex = user.get("sex")
    want = user.get("search_want") or "A"
    if not sex:
        await _notify(client, requeue_id,
                      get_message(lang, "chat.inactivity_ended"),
                      reply_markup=await build_main_keyboard(lang))
        return
    is_vip = subscription_is_active(user.get("subscription"),
                                    required_plan="vip")
    await storage.set_user(requeue_id, {"status": "chatting"}, chat=True)
    result = await storage.search_partner(
        f"queue2:{sex}:{want}", requeue_id, sex, want,
        premium=(want != "A"), vip=is_vip,
        filters=normalize_vip_filters(user.get("vip_filters"))
        if is_vip else None,
        age=user.get("age"), country=user.get("country"),
        paid=subscription_is_active(user.get("subscription")))
    if result and result[0] == "MATCH":
        partner_id = int(result[1])
        partner = await storage.get_user(partner_id) or {}
        await storage.set_user(requeue_id, {"status": "chatting",
                                            "in_chat": partner_id},
                               chat=True)
        await storage.set_user(partner_id, {"status": "chatting",
                                            "in_chat": requeue_id},
                               chat=True)
        await storage.start_chat_activity(requeue_id, partner_id)
        for uid, viewer, other in ((requeue_id, user, partner),
                                   (partner_id, partner, user)):
            vlang = (viewer or {}).get("lang")
            paid = subscription_is_active(viewer.get("subscription"))
            text = get_message(vlang, "chat.match_found").format(
                other.get("sex") if paid
                else get_message(vlang, "chat.label_gender"))
            if subscription_is_active(other.get("subscription"),
                                      required_plan="vip"):
                text = get_message(vlang, "vip_label") + text
            if subscription_is_active(viewer.get("subscription"),
                                      required_plan="vip"):
                info = partner_info(other)
                unknown = get_message(vlang, "vip.unknown")
                text += "\n" + get_message(
                    vlang, "vip.partner_info").format(
                    gender=info["gender"] or unknown,
                    age=info["age"] if info["age"] is not None else unknown,
                    country=info["country"] or unknown)
            await _notify(client, uid, text,
                          reply_markup=ReplyKeyboardRemove())
    else:
        await _notify(client, requeue_id,
                      get_message(lang, "chat.partner_away_requeue"))


async def check_dead_chats(client: Client):
    """Every minute, end chats silent for DEAD_CHAT_SECONDS (30 min)."""
    logging.info("Starting dead-chat check task")
    while True:
        try:
            now = time.time()
            due = await storage.due_chat_activity(now - DEAD_CHAT_SECONDS)
            for pair in due:
                try:
                    if not await storage.claim_chat_activity(pair):
                        continue
                    data = await storage.get_chat_activity(pair)
                    a_id, b_id = (int(x) for x in pair.split(":"))
                    action = dead_chat_action(
                        data.get("matched_at"), data.get("last_at"),
                        data.get("last_a"), data.get("last_b"), now)
                    if action is None:
                        # A message just arrived; restore with the
                        # fresh sweepable score.
                        last_a = float(data.get("last_a") or 0)
                        last_b = float(data.get("last_b") or 0)
                        score = float(data.get("last_at") or now) \
                            if last_a > 0 and last_b > 0 \
                            else float(data.get("matched_at") or now)
                        await storage.restore_chat_activity(pair, score)
                        continue
                    a_user = await storage.get_user(a_id)
                    b_user = await storage.get_user(b_id)
                    if not a_user or not b_user \
                            or int(a_user.get("in_chat") or 0) != b_id \
                            or int(b_user.get("in_chat") or 0) != a_id:
                        await storage.clear_chat_activity(a_id, b_id)
                        continue
                    await _end_dead_chat(client, a_id, b_id,
                                         a_user, b_user, action)
                except Exception as e:
                    logging.error(f"Dead-chat sweep error for {pair}: {e}")
        except Exception as e:
            logging.error(f"Error in dead-chat check: {e}")
        await asyncio.sleep(60)
