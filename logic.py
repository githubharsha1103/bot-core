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

# VIP priority matching: VIP waiters are picked before free/premium
# waiters, except that a non-VIP waiter who has already waited this
# long goes first (aging), so free users are never starved forever.
VIP_AGING_SECONDS = 90
# Reconnect: a request stays answerable this long, and the same
# partner cannot be re-requested inside the cooldown (anti-spam).
RECONNECT_TTL_SECONDS = 120
RECONNECT_COOLDOWN_SECONDS = 600
# Dead-chat detection (owner decision): minimum 30 minutes. A chat with
# no activity from either side for this long ends for both; a partner
# who never sent a single message in this long is treated as away and
# the active side is re-queued instead of stranded.
DEAD_CHAT_SECONDS = 1800
# VIP age-filter choices. Ranges deliberately start at 18: the filter
# must never be usable to target minors. (0, 0) means "any age".
VIP_AGE_RANGES = ((0, 0), (18, 24), (25, 34), (35, 44), (45, 80))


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
            acceptable.add(discounted_price(price, promo_percent(promo, plan)))
    expected = discounted_price(price, discount) if discount else price

    if total_amount not in acceptable:
        if strict_amount:
            return False, "wrong_amount", plan, package, expected
        return True, "amount_mismatch", plan, package, expected
    return True, "ok", plan, package, expected


def promo_percent(promo, plan=None):
    """Discount % for a plan; legacy codes use one value for both."""
    if not promo:
        return 0
    key = "vip_value" if plan == "vip" else "premium_value"
    value = promo.get(key, promo.get("value", 0))
    try:
        return max(0, min(90, int(value or 0)))
    except (TypeError, ValueError):
        return 0


def promo_was_applied(total_amount, package, user):
    """True when this payment actually used the user's promo discount,
    so the discount can be consumed exactly once."""
    if not package or not user:
        return False
    try:
        discount = int(user.get("promo_discount") or 0)
    except (TypeError, ValueError):
        return False
    percents = {discount}
    for field in ("promo_discount_premium", "promo_discount_vip"):
        try:
            percents.add(int(user.get(field) or 0))
        except (TypeError, ValueError):
            pass
    return any(
        percent > 0
        and total_amount == discounted_price(package["price"][0], percent)
        and total_amount != package["price"][0]
        for percent in percents)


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


# --- VIP partner filters -------------------------------------------------

def normalize_vip_filters(raw):
    """Canonical VIP filter dict from Mongo/Valkey/JSON shapes.

    Returns {"age_min": int, "age_max": int, "country": str} where
    age_min == 0 means any age and country == "" means any country.
    Invalid values degrade to "any" rather than blocking matches.
    """
    data = parse_subscription(raw)  # same dict/JSON-string handling
    age_min = parse_age(data.get("age_min")) or 0
    age_max = parse_age(data.get("age_max")) or 0
    if (age_min, age_max) not in VIP_AGE_RANGES:
        age_min, age_max = 0, 0
    country = data.get("country") or ""
    if not isinstance(country, str) or country.strip().lower() in ("", "earth", "any"):
        country = ""
    else:
        country = country.strip()
    gender = str(data.get("gender") or "").strip().upper()
    if gender not in ("M", "F"):
        gender = ""
    return {"age_min": age_min, "age_max": age_max, "country": country,
            "gender": gender}


def vip_filters_active(filters):
    f = normalize_vip_filters(filters)
    return bool(f["age_min"] or f["country"] or f["gender"])


def partner_matches_filters(partner, filters):
    """True when ``partner`` satisfies a VIP user's filters.

    Unknown age/country never satisfies an active filter: a VIP who
    asked for e.g. India must not silently get an unknown country.
    """
    f = normalize_vip_filters(filters)
    if not partner:
        return not vip_filters_active(f)
    if f["age_min"]:
        age = parse_age(partner.get("age"))
        if age is None or not f["age_min"] <= age <= f["age_max"]:
            return False
    if f["country"] and (partner.get("country") or "") != f["country"]:
        return False
    if f["gender"] and (partner.get("sex") or "") != f["gender"]:
        return False
    return True


def choose_candidate(heads, now, aging=VIP_AGING_SECONDS):
    """Pick the winning queue head; mirrors the matchmaking Lua.

    ``heads`` is an iterable of {"id", "score", "tier"} where tier is
    "vip" or "normal" and score is the queue timestamp. Rule:
    1. A normal waiter aged >= ``aging`` seconds goes first (oldest).
    2. Otherwise the oldest VIP waiter.
    3. Otherwise the oldest normal waiter.
    Returns the chosen head dict, or None.
    """
    heads = [h for h in heads if h]
    if not heads:
        return None
    aged = [h for h in heads
            if h.get("tier") != "vip" and now - float(h["score"]) >= aging]
    if aged:
        return min(aged, key=lambda h: float(h["score"]))
    vip = [h for h in heads if h.get("tier") == "vip"]
    if vip:
        return min(vip, key=lambda h: float(h["score"]))
    return min(heads, key=lambda h: float(h["score"]))


def partner_info(partner):
    """Sanitised partner details shown to a VIP viewer on match.

    Exact age is only shown for adults; a minor's age is never
    disclosed. Missing values come back as None.
    """
    partner = partner or {}
    age = parse_age(partner.get("age"))
    return {
        "gender": partner.get("sex") if partner.get("sex") in ("M", "F") else None,
        "age": age if age is not None and age >= 18 else None,
        "country": (partner.get("country") or None)
                   if (partner.get("country") or "") not in ("", "Earth") else None,
    }


def is_banned(user):
    ban = parse_subscription((user or {}).get("ban"))
    return _truthy(ban.get("active"))


def reconnect_eligibility(requester, partner, reported_either=False,
                          cooldown=False, pending=False):
    """(ok, reason) for a Premium/VIP reconnect request to the last partner.

    Consent is handled by the caller (partner searching = direct
    match, partner idle = accept/decline request); this checks the
    hard blocks: VIP status, a real last partner, neither side in a
    chat, no ban, no report between them, no spam cooldown/pending.
    """
    if not requester or not subscription_is_active(
            requester.get("subscription")):
        return False, "not_paid"
    if requester.get("in_chat"):
        return False, "in_chat"
    if not partner:
        return False, "no_partner"
    if partner.get("in_chat"):
        return False, "partner_busy"
    if is_banned(requester) or is_banned(partner):
        return False, "banned"
    if reported_either:
        return False, "reported"
    if pending:
        return False, "pending"
    if cooldown:
        return False, "cooldown"
    return True, "ok"


def chat_pair_key(user_a, user_b):
    """Canonical member name for a chat pair (order-independent)."""
    a, b = sorted((int(user_a), int(user_b)))
    return f"{a}:{b}"


def dead_chat_action(matched_at, last_activity_at, a_last_message_at,
                     b_last_message_at, now,
                     threshold=DEAD_CHAT_SECONDS):
    """Decide what the dead-chat sweeper should do with one chat.

    Returns None (leave it), "inactivity" (end for both, no requeue),
    or "requeue_a" / "requeue_b" (that side was active while the other
    never sent a single message; end the chat and re-queue the active
    side). Missing timestamps (pre-existing chats at deploy) never
    trigger an ending: the caller seeds them as "now" first.
    """
    try:
        matched_at = float(matched_at)
        last_activity_at = float(last_activity_at)
        now = float(now)
    except (TypeError, ValueError):
        return None
    if matched_at <= 0 or last_activity_at <= 0:
        return None

    def _ts(value):
        try:
            return float(value) if value else 0.0
        except (TypeError, ValueError):
            return 0.0

    a_last = _ts(a_last_message_at)
    b_last = _ts(b_last_message_at)

    # Case 1: one side never messaged in `threshold` since the match,
    # while the other side is still around (messaged within the
    # window). If the "active" side has also been silent for the full
    # window this is plain inactivity, handled below, so dead users
    # are never re-queued into a loop.
    if now - matched_at >= threshold:
        if a_last <= 0 and b_last > 0 and now - b_last < threshold:
            return "requeue_b"
        if b_last <= 0 and a_last > 0 and now - a_last < threshold:
            return "requeue_a"

    # Case 2: no conversation activity from either side.
    if now - last_activity_at >= threshold:
        return "inactivity"
    return None


# --- In-chat gifts (own-bot Stars gifts; bot keeps 100%) ---
GIFTS = {
    "rose": {"emoji": "🌹", "name": "Rose", "price": 25},
    "heart": {"emoji": "❤️", "name": "Heart", "price": 50},
    "fire": {"emoji": "🔥", "name": "Fire", "price": 100},
    "crown": {"emoji": "👑", "name": "Crown", "price": 250},
    "diamond": {"emoji": "💎", "name": "Diamond", "price": 500},
}
GIFT_LAST_PARTNER_WINDOW = 600  # seconds after chat ends


def gift_badge(count):
    try:
        count = int(count or 0)
    except (TypeError, ValueError):
        count = 0
    if count >= 200:
        return "👑 Star"
    if count >= 50:
        return "🔥 Hot"
    if count >= 10:
        return "🌹 Popular"
    return "🌱 New"


def top_gift(gift_counts):
    if not isinstance(gift_counts, dict) or not gift_counts:
        return None
    best = None
    for gift_id, count in gift_counts.items():
        if gift_id in GIFTS and int(count or 0) > 0:
            if best is None or GIFTS[gift_id]["price"] > GIFTS[best]["price"]:
                best = gift_id
    return best


def parse_gift_payload(payload):
    """gift-<gift_id>-<receiver_id> -> (gift_id, receiver_id) or (None, None)."""
    parts = str(payload or "").split("-")
    if len(parts) != 3 or parts[0] != "gift" or parts[1] not in GIFTS:
        return None, None
    try:
        receiver_id = int(parts[2])
    except ValueError:
        return None, None
    if receiver_id <= 0:
        return None, None
    return parts[1], receiver_id


def gift_eligible(sender, receiver):
    """Both sides must have stored age >= 18."""
    for user in (sender, receiver):
        try:
            if int((user or {}).get("age") or 0) < 18:
                return False
        except (TypeError, ValueError):
            return False
    return True
