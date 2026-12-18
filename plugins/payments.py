from pyrogram import Client, filters
from pyrogram.types import Message, PreCheckoutQuery
from pyrogram.enums import ChatMemberStatus, MessageServiceType
from pyrogram.errors import UserNotParticipant
import aiohttp

from utils import storage, database, get_message, SUBSCRIPTIONS, GROUP_ID, FB_ACCESS, PIXEL_ID
from logic import (
    GIFTS,
    compute_new_expiry,
    gift_badge,
    gift_eligible,
    parse_gift_payload,
    current_plan,
    parse_subscription_payload,
    promo_was_applied,
    validate_subscription_payment,
)
from datetime import datetime, UTC, timedelta
import asyncio, logging
import time

UNBAN_PRICE_STARS = 400


async def _ledger_start(charge_id, user_id, payload, amount, currency):
    """Record a payment before granting. Returns False for a duplicate
    charge that was already fully processed."""
    if not charge_id:
        logging.warning("Payment without charge id for user %s payload=%r", user_id, payload)
        return True
    existing = await database.get_payment(charge_id)
    if existing and existing.get("status") == "completed":
        return False
    if existing:
        return True  # earlier attempt did not finish; grant now
    inserted = await database.record_payment({
        "charge_id": charge_id,
        "user_id": user_id,
        "payload": payload,
        "amount": amount,
        "currency": currency,
        "status": "received",
        "created_at": datetime.now(UTC),
    })
    if not inserted:
        existing = await database.get_payment(charge_id)
        return not (existing and existing.get("status") == "completed")
    return True


async def _ledger_finish(charge_id, status, **fields):
    if charge_id:
        await database.update_payment(
            charge_id, {"status": status, "updated_at": datetime.now(UTC), **fields})


@Client.on_pre_checkout_query(group=-9)
async def pre_checkout_query(client: Client, query: PreCheckoutQuery):
    payload = query.invoice_payload or ""
    plan, _package_id = parse_subscription_payload(payload)

    if plan in ("premium", "vip"):
        user = await storage.get_user(query.from_user.id)
        if not user:
            await query.answer(False, "Profile not found. Please restart the bot with /start.")
            return
        if plan == "premium" and current_plan(user.get("subscription")) == "vip":
            await query.answer(False, "You already have VIP. Extend VIP instead of buying Premium.")
            return
        ok, reason, _plan, _package, _expected = validate_subscription_payment(
            payload, query.currency, query.total_amount, SUBSCRIPTIONS,
            user=user, strict_amount=True)
        if ok:
            await query.answer(ok=True)
        else:
            logging.warning("Pre-checkout rejected for user %s: %s payload=%r amount=%s %s",
                            query.from_user.id, reason, payload,
                            query.total_amount, query.currency)
            await query.answer(False, "This payment could not be verified. Please reopen /premium and try again.")
        return

    gift_id, receiver_id = parse_gift_payload(payload)
    if gift_id:
        sender = await storage.get_user(query.from_user.id)
        receiver = await storage.get_user(receiver_id)
        if not sender or not receiver:
            await query.answer(False, "Profile not found. Please restart the bot with /start.")
        elif query.currency != "XTR" or query.total_amount != GIFTS[gift_id]["price"]:
            await query.answer(False, "This payment could not be verified.")
        elif receiver_id == query.from_user.id or not gift_eligible(sender, receiver):
            await query.answer(False, "Gifts are only available between adult (18+) chat partners.")
        else:
            await query.answer(True)
        return

    if payload.startswith("unban"):
        user = await storage.get_user(query.from_user.id)
        if not user:
            await query.answer(False, "Profile not found. Please restart the bot with /start.")
        elif query.currency != "XTR" or query.total_amount != UNBAN_PRICE_STARS:
            await query.answer(False, "This payment could not be verified.")
        elif (user.get('ban') or {}).get('totals', 0) >= 5:
            await query.answer(False, "You have been banned too many times")
        elif not (user.get('ban') or {}).get('active'):
            await query.answer(False, "You are not banned")
        else:
            await query.answer(True)
        return

    await query.answer(False, "Unknown payment. Please contact support.")


@Client.on_message(filters.successful_payment, group=-9)
async def successful_payment(client: Client, message: Message):
    payment_info = message.successful_payment
    payload = payment_info.invoice_payload
    charge_id = getattr(payment_info, "telegram_payment_charge_id", None)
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

    if not await _ledger_start(charge_id, user_id, payload,
                               payment_info.total_amount, payment_info.currency):
        logging.info("Duplicate successful payment ignored for user %s charge=%s", user_id, charge_id)
        message.stop_propagation()
        return

    plan_type, package_id = parse_subscription_payload(payload)
    if plan_type in ("premium", "vip"):
        lang = user.get("lang") or "en"
        ok, reason, _plan, package, _expected = validate_subscription_payment(
            payload, payment_info.currency, payment_info.total_amount,
            SUBSCRIPTIONS, user=user, strict_amount=False)
        if not ok or package is None:
            logging.error("Unidentifiable subscription payment for user %s: %s payload=%r",
                          user_id, reason, payload)
            await _ledger_finish(charge_id, "unidentified", reason=reason)
            await message.reply("Your payment was received, but we could not identify the subscription package. Please contact support.")
            message.stop_propagation()
            return
        if reason == "amount_mismatch":
            logging.warning("Subscription amount mismatch for user %s charge=%s amount=%s",
                            user_id, charge_id, payment_info.total_amount)

        # Extend from current expiry; Premium->VIP converts remaining
        # Premium time 1:1 (see logic.compute_new_expiry).
        try:
            expires_at = compute_new_expiry(
                user.get("subscription"), plan_type, package["duration"])
        except ValueError:
            logging.error("Downgrade payment refused for user %s payload=%r", user_id, payload)
            await _ledger_finish(charge_id, "downgrade_refused")
            await message.reply("Your payment was received, but Premium cannot replace an active VIP subscription. Please contact support for a refund.")
            message.stop_propagation()
            return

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

        # Consume the promo discount exactly once, only if it was used.
        promo_consumed = promo_was_applied(payment_info.total_amount, package, user)
        cache_update = {"subscription": subscription_data}
        if promo_consumed:
            cache_update.update({"promo_discount": 0, "promo_code": ""})
            try:
                await database.update_user(
                    user_id, {"promo_discount": 0, "promo_code": ""})
            except Exception:
                logging.exception("Failed to consume promo for user %s", user_id)

        try:
            await storage.set_user(user_id, cache_update)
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

        await _ledger_finish(charge_id, "completed", plan=plan_type,
                             package_id=package_id,
                             expires_at=expires_at,
                             promo_consumed=promo_consumed,
                             amount_mismatch=(reason == "amount_mismatch"))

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

    elif parse_gift_payload(payload)[0]:
        gift_id, receiver_id = parse_gift_payload(payload)
        gift = GIFTS[gift_id]
        lang = user.get("lang") or "en"
        if payment_info.currency != "XTR" or payment_info.total_amount != gift["price"]:
            logging.warning("Gift amount mismatch for user %s charge=%s", user_id, charge_id)
        receiver_doc = await database.record_gift(user_id, receiver_id, gift_id, gift["price"])
        count = int((receiver_doc or {}).get("gifts_received") or 0)
        try:
            await storage.set_user(receiver_id, {
                "gifts_received": count,
                "gift_counts": (receiver_doc or {}).get("gift_counts") or {}})
        except Exception:
            logging.exception("Failed to update gift cache for %s", receiver_id)
        await _ledger_finish(charge_id, "completed", plan="gift",
                             gift_id=gift_id, receiver_id=receiver_id)
        receiver = await storage.get_user(receiver_id)
        rlang = (receiver or {}).get("lang") or "en"
        try:
            await client.send_message(receiver_id, get_message(rlang, "gift.received").format(
                emoji=gift["emoji"], name=gift["name"], count=count,
                badge=gift_badge(count)))
        except Exception:
            logging.exception("Gift notification failed for %s", receiver_id)
        await message.reply(get_message(lang, "gift.sent").format(
            emoji=gift["emoji"], name=gift["name"]))

    elif payload.startswith("unban"):
        if payment_info.currency != "XTR" or payment_info.total_amount != UNBAN_PRICE_STARS:
            logging.warning("Unban amount mismatch for user %s charge=%s", user_id, charge_id)
        lang_user = user.get("lang")
        await storage.unban_user(user_id)
        await _ledger_finish(charge_id, "completed", plan="unban")
        await message.reply(get_message(lang_user, 'unban_alert'))
    else:
        logging.error("Unknown successful payment payload for user %s: %r", user_id, payload)
        await _ledger_finish(charge_id, "unidentified", reason="unknown_payload")

    message.stop_propagation()

@Client.on_message(filters.service, group=-9)
async def check_service(client: Client, message: Message):
    type_service = message.service
    if type_service == MessageServiceType.REFUNDED_PAYMENT:
        refunded = message.refunded_payment
        payload = refunded.invoice_payload
        charge_id = getattr(refunded, "telegram_payment_charge_id", None)
        args = payload.split("-")
        user_id = message.chat.id
        match args[0]:
            case "premium" | "vip":
                try:
                    await _ledger_finish(charge_id, "refunded")
                    # A later completed purchase supersedes this refund:
                    # do not deactivate a subscription the user paid for again.
                    if await database.has_later_completed_payment(user_id, charge_id):
                        logging.info("Refund for superseded payment ignored for user %s", user_id)
                        message.stop_propagation()
                        return
                    await asyncio.gather(
                        storage.remove_subscription(user_id),
                        database.update_user(user_id, {"subscription.active": False})
                    )
                    user_data = await storage.get_user(user_id)
                    if user_data and isinstance(user_data.get('subscription'), dict):
                        user_data['subscription']['active'] = False
                        await storage.set_user(user_id, user_data)

                    try:
                        get_user = await client.get_chat_member(GROUP_ID, user_id)
                        if get_user and get_user.status == ChatMemberStatus.MEMBER:
                            await client.ban_chat_member(GROUP_ID, user_id)
                            await client.unban_chat_member(GROUP_ID, user_id)
                    except UserNotParticipant:
                        pass
                except Exception as e:
                    logging.error(f"Error refunding user {user_id}: {e}")
            case "gift":
                try:
                    await _ledger_finish(charge_id, "refunded")
                    gift_id, receiver_id = parse_gift_payload(payload)
                    if gift_id:
                        doc = await database.record_gift(
                            user_id, receiver_id, gift_id,
                            GIFTS[gift_id]["price"], delta=-1)
                        await storage.set_user(receiver_id, {
                            "gifts_received": int((doc or {}).get("gifts_received") or 0),
                            "gift_counts": (doc or {}).get("gift_counts") or {}})
                except Exception as e:
                    logging.error(f"Error refunding gift user {user_id}: {e}")
            case "unban":
                try:
                    await _ledger_finish(charge_id, "refunded")
                    userdata = await storage.get_user(user_id)
                    if userdata:
                        await storage.ban_user(user_id, userdata)
                except Exception as e:
                    logging.error(f"Error refunding user {user_id}: {e}")

        message.stop_propagation()
