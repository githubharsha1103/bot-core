"""Pure business-logic helpers for @flirty_robot.

Kept free of Telegram/Mongo/Valkey imports so the entitlement, payment,
promo, age-gate and report rules can be unit-tested without the bot stack
or any production config files.
"""

import json
from datetime import datetime, timedelta, timezone

QUEUE_TTL_SECONDS = 300          # matchmaking queue entries older than this are stale
WAIT_NOTICE_SECONDS = 120        # tell a waiting user we are still searching
PAID_PLANS = ("premium", "vip")


def _truthy(value):
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes")
    return bool(value)


def parse_subscription(value):
    """Return the subscription dict from Mongo/Valkey shapes, else {}."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value:
        try:
            parsed = json.loads(value)
        except (ValueError, TypeError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def parse_datetime(value):
    """Parse an expiry into an aware UTC datetime, or None.

    Naive datetimes/strings are treated as UTC: expiry values written by
    the bot are UTC ISO strings, and admin grants use naive local
    datetimes that were historically compared as-is.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(value, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    elif isinstance(value, str) and value.strip():
        text = value.strip().replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def subscription_expiry(subscription):
    return parse_datetime(parse_subscription(subscription).get("expires_at"))


def subscription_is_active(subscription, now=None, required_plan=None):
    """True only for a paid plan whose expiry is still in the future.

    The ``active`` flag alone is not trusted: if the expiry sweep missed
    a user, entitlement must still end at ``expires_at``. A missing or
    unparseable expiry is treated as inactive.
    """
    sub = parse_subscription(subscription)
    if not _truthy(sub.get("active")):
        return False
    plan = str(sub.get("plan") or "").lower()
    if plan not in PAID_PLANS:
        return False
    if required_plan == "vip" and plan != "vip":
        return False
    if required_plan == "premium" and plan not in PAID_PLANS:
        return False
    expires_at = subscription_expiry(sub)
    if expires_at is None:
        return False
    now = parse_datetime(now) or datetime.now(timezone.utc)
    return expires_at > now


def current_plan(subscription, now=None):
    """The user's currently-entitled plan: 'vip', 'premium' or None."""
    if subscription_is_active(subscription, now=now, required_plan="vip"):
        return "vip"
    if subscription_is_active(subscription, now=now):
        return "premium"
    return None


def compute_new_expiry(current_subscription, new_plan, duration_days, now=None):
    """Expiry after buying ``duration_days`` of ``new_plan``.

    Rule (no paid time is ever discarded):
    - New/expired subscription: ``now + duration``.
    - Same-plan renewal: current expiry + duration.
    - Premium -> VIP upgrade: current Premium expiry + VIP duration, i.e.
      remaining Premium time is converted 1:1 into VIP time on top of the
      purchased VIP period.
    - VIP -> Premium is a downgrade and raises ValueError; callers must
      refuse it instead of silently downgrading remaining VIP time.
    """
    if new_plan not in PAID_PLANS:
        raise ValueError(f"unknown plan: {new_plan!r}")
    duration = timedelta(days=float(duration_days))
    if duration <= timedelta(0):
        raise ValueError("duration must be positive")
    now = parse_datetime(now) or datetime.now(timezone.utc)
    plan_now = current_plan(current_subscription, now=now)
    if plan_now == "vip" and new_plan == "premium":
        raise ValueError("cannot buy Premium while VIP is active")
    if plan_now is None:
        return now + duration
    return max(now, subscription_expiry(current_subscription)) + duration


def discounted_price(price, discount_percent):
    """Stars price after a promo discount, matching the historical
    truncation behaviour used when invoices were created."""
    try:
        percent = float(discount_percent or 0)
    except (TypeError, ValueError):
        percent = 0
    percent = min(max(percent, 0), 100)
    return int(price * (1 - percent / 100))


def find_package(subscriptions, plan, package_id):
    packages = (subscriptions or {}).get(plan, {}).get("packages", [])
    for package in packages:
        if package.get("id") == package_id:
            return package
    return None


def parse_subscription_payload(payload):
    """'premium-3' -> ('premium', 3); anything else -> (None, None)."""
    if not isinstance(payload, str):
        return None, None
    plan, sep, raw_id = payload.partition("-")
    if not sep or plan not in PAID_PLANS:
        return None, None
    try:
        return plan, int(raw_id)
    except ValueError:
        return None, None


def validate_subscription_payment(payload, currency, total_amount,
                                  subscriptions, user=None,
                                  strict_amount=True):
    """Validate a Stars subscription payment before granting entitlement.

    Returns (ok, reason, plan, package, expected_amount). With
    ``strict_amount`` (pre-checkout) the amount must equal the package
    price or the user's currently-active promo price. Without it
    (successful payment, money already taken) an amount mismatch is
    reported in ``reason`` but does not block granting.
    """
    plan, package_id = parse_subscription_payload(payload)
    if plan is None:
        return False, "unknown_payload", None, None, None
    if not (subscriptions or {}).get("star_payment", True):
        return False, "star_payments_disabled", plan, None, None
    if currency != "XTR":
        return False, "wrong_currency", plan, None, None
    package = find_package(subscriptions, plan, package_id)
    if package is None:
        return False, "unknown_package", plan, None, None

    price = package["price"][0]
    acceptable = {price}
    discount = 0
    if user:
        try:
            discount = int(user.get("promo_discount") or 0)
        except (TypeError, ValueError):
            discount = 0
        promo = (subscriptions or {}).get("promocodes", {}).get(
            user.get("promo_code"))
        if discount > 0 and promo and promo.get("active"):
            acceptable.add(discounted_price(price, promo.get("value", discount)))
    expected = discounted_price(price, discount) if discount else price

    if total_amount not in acceptable:
        if strict_amount:
            return False, "wrong_amount", plan, package, expected
        return True, "amount_mismatch", plan, package, expected
    return True, "ok", plan, package, expected


def promo_was_applied(total_amount, package, user):
    """True when this payment actually used the user's promo discount,
    so the discount can be consumed exactly once."""
    if not package or not user:
        return False
    try:
        discount = int(user.get("promo_discount") or 0)
    except (TypeError, ValueError):
        return False
    if discount <= 0:
        return False
    return total_amount == discounted_price(package["price"][0], discount) \
        and total_amount != package["price"][0]


def is_promo_cancel(text):
    """Typed promo input that means 'cancel', including any command."""
    if not isinstance(text, str):
        return False
    cleaned = text.strip().lower()
    return cleaned.startswith("/") or cleaned in (
        "cancel", "❌ cancel", "cancel ❌", "stop", "exit", "back")


def parse_age(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def adult_allowed(user):
    """18+ features require the self-declared flag AND stored age >= 18."""
    if not user or not _truthy(user.get("adult")):
        return False
    age = parse_age(user.get("age"))
    return age is not None and age >= 18


def age_is_adult(user):
    age = parse_age((user or {}).get("age"))
    return age is not None and age >= 18


def report_target(user, user_id=None):
    """Current chat partner if in a chat, else the last partner."""
    if not user:
        return 0
    for key in ("in_chat", "last_partner"):
        try:
            target = int(user.get(key) or 0)
        except (TypeError, ValueError):
            target = 0
        if target and target != user_id:
            return target
    return 0


def queue_entry_is_stale(queued_at, now=None, ttl=QUEUE_TTL_SECONDS):
    try:
        queued_at = float(queued_at)
    except (TypeError, ValueError):
        return True
    now_ts = (parse_datetime(now) or datetime.now(timezone.utc)).timestamp() \
        if not isinstance(now, (int, float)) else float(now)
    return queued_at <= now_ts - ttl
