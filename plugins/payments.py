from pyrogram import Client, filters
from pyrogram.types import Message, PreCheckoutQuery
from pyrogram.enums import ChatMemberStatus, MessageServiceType
from pyrogram.errors import UserNotParticipant
import aiohttp

from utils import storage, database, get_message, SUBSCRIPTIONS, GROUP_ID, FB_ACCESS, PIXEL_ID
from datetime import datetime, UTC, timedelta
import asyncio, logging
import time


@Client.on_pre_checkout_query(group=-9)
async def pre_checkout_query(client: Client, query: PreCheckoutQuery):
    payload = query.invoice_payload.split('-')
    match payload[0]:
        case 'premium' | 'vip':
            if not SUBSCRIPTIONS.get("star_payment", True):
                await query.answer(False, "Star payments are currently disabled")
            else:
                await query.answer(ok=True)
        case 'unban':
            user = await storage.get_user(query.from_user.id)
            if user:
                if user['ban']['totals'] >= 5:
                    await query.answer(False, "You have been banned too many times")
                elif not user['ban']['active']:
                    await query.answer(False, "You are not banned")
                else:
                    await query.answer(True)

@Client.on_message(filters.successful_payment, group=-9)
async def successful_payment(client: Client, message: Message):
    payment_info = message.successful_payment
    payload = payment_info.invoice_payload
    user_id = message.from_user.id if message.from_user else (message.chat.id if message.chat else None)
    if not user_id:
        logging.error("Payment received without a user_id (payload=%r)", payload)
        message.stop_propagation()
        return

    user = await storage.get_user(user_id)
    if not user:
        user = await database.get_user(user_id)
    if not user:
        logging.error("Payment received for user %s without a registered user record", user_id)
        await message.reply("Your payment was received, but we could not find your profile. Please contact support with your Telegram ID.")
        message.stop_propagation()
        return

    payload_parts = payload.split("-", 1)
    if len(payload_parts) != 2:
        logging.error("Invalid successful payment payload for user %s: %r", user_id, payload)
        message.stop_propagation()
        return

    plan_type = payload_parts[0]
    match plan_type:
        case 'premium' | 'vip':
            try:
                package_id = int(payload_parts[1])
            except ValueError:
                logging.error("Invalid subscription package in payment payload for user %s: %r", user_id, payload)
                message.stop_propagation()
                return

            lang = user.get("lang") or "en"
            package = next((p for p in SUBSCRIPTIONS.get(plan_type, {}).get("packages", []) if p["id"] == package_id), None)
            if not package:
                logging.error("Unknown %s package %s in successful payment for user %s", plan_type, package_id, user_id)
                await message.reply("Your payment was received, but we could not identify the subscription package. Please contact support.")
                message.stop_propagation()
                return

            duration = package["duration"]
            expires_at = datetime.now(UTC) + timedelta(days=duration)
            subscription_data = {
                "active": True,
                "expires_at": expires_at.isoformat(),
                "plan": plan_type
            }

            # Persist the entitlement before optional Telegram or analytics operations.
            update_result = await database.update_user(user_id, {"subscription": subscription_data})
            if update_result is None or update_result.matched_count == 0:
                logging.error("Could not persist %s subscription for paid user %s", plan_type, user_id)
                await message.reply("Your payment was received, but your subscription could not be activated automatically. Please contact support.")
                message.stop_propagation()
                return

            try:
                await storage.set_user(user_id, {"subscription": subscription_data})
            except Exception:
                logging.exception("Failed to update subscription cache for user %s", user_id)
                try:
                    await storage.client.delete(f"userdata:{user_id}")
                except Exception:
                    logging.exception("Failed to invalidate stale subscription cache for user %s", user_id)

            try:
                await storage.add_subscription(user_id, expires_at.timestamp())
            except Exception:
                logging.exception("Failed to schedule subscription expiry for user %s", user_id)

            if plan_type == "vip":
                try:
                    member = await client.get_chat_member(GROUP_ID, user_id)
                    if member and member.status == ChatMemberStatus.BANNED:
                        await client.unban_chat_member(GROUP_ID, user_id)
                except UserNotParticipant:
                    pass
                except Exception:
                    logging.exception("VIP subscription activated but group unban failed for user %s", user_id)

            ref_id = user.get("refId", "tg") or "tg"
            if ref_id not in ("tg", "fb") and not str(ref_id).startswith("_tgr"):
                try:
                    get_data_info = await database.get_ads_info(ref_id)
                    if get_data_info:
                        async with aiohttp.ClientSession() as session:
                            async with session.post(
                                f"https://graph.facebook.com/v24.0/{PIXEL_ID}/events",
                                params={"access_token": FB_ACCESS},
                                json={"data": [{
                                    "event_name": "Purchase",
                                    "event_time": int(time.time()),
                                    "action_source": "website",
                                    "user_data": {
                                        "client_user_agent": get_data_info.get("user_agent"),
                                        "fbc": get_data_info.get("user")
                                    },
                                    "custom_data": {
                                        "currency": "USD",
                                        "value": str(payment_info.total_amount * 0.013)
                                    }
                                }]}
                            ) as resp:
                                if resp.status != 200:
                                    logging.error("Facebook purchase event failed for user %s: %s", user_id, await resp.text())
                except Exception:
                    logging.exception("Purchase analytics failed for user %s", user_id)

            await message.reply(get_message(lang, "subscription.success").format(expiry=expires_at.strftime("%Y-%m-%d")))
        
        case 'unban':
            lang_user = user.get("lang")
            await storage.unban_user(user_id)
            await message.reply(get_message(lang_user, 'unban_alert'))

    
    message.stop_propagation()

@Client.on_message(filters.service, group=-9)
async def check_service(client: Client, message: Message):
    type_service = message.service
    if type_service == MessageServiceType.REFUNDED_PAYMENT:
        payload = message.refunded_payment.invoice_payload
        args = payload.split("-")
        user_id = message.chat.id
        match args[0]:
            case "premium" | "vip":
                try:
                    await asyncio.gather(
                        storage.remove_subscription(user_id),
                        database.update_user(user_id, {"subscription.active": False})
                    )
                    user_data = await storage.get_user(user_id)
                    
                    get_user = await client.get_chat_member(GROUP_ID, user_id)
                    if get_user and get_user.status == ChatMemberStatus.MEMBER:
                        await client.ban_chat_member(GROUP_ID, user_id)

                    # Update Cache
                    if user_data:
                        if 'subscription' in user_data:
                            user_data['subscription']['active'] = False
                            await storage.set_user(user_id, user_data)
                except Exception as e:
                    logging.error(f"Error refunding user {user_id}: {e}")
            case "unban":
                try:
                    userdata = await storage.get_user(user_id)
                    await storage.ban_user(user_id, userdata)
                except Exception as e:
                    logging.error(f"Error refunding user {user_id}: {e}")
                    
        message.stop_propagation()
                
       
