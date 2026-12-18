import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from logic import (
    DEAD_CHAT_SECONDS,
    VIP_AGE_RANGES,
    chat_pair_key,
    dead_chat_action,
    adult_allowed,
    choose_candidate,
    compute_new_expiry,
    current_plan,
    is_promo_cancel,
    normalize_vip_filters,
    partner_info,
    partner_matches_filters,
    promo_was_applied,
    queue_entry_is_stale,
    reconnect_eligibility,
    report_target,
    subscription_is_active,
    validate_subscription_payment,
    vip_filters_active,
)

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)

SUBSCRIPTIONS = {
    "star_payment": True,
    "premium": {"packages": [
        {"id": 1, "duration": 7, "price": [100]},
        {"id": 2, "duration": 30, "price": [250]},
    ]},
    "vip": {"packages": [
        {"id": 1, "duration": 30, "price": [500]},
    ]},
    "promocodes": {"SAVE20": {"active": True, "value": 20}},
}


def sub(plan, days_left, active=True):
    return {"active": active, "plan": plan,
            "expires_at": (NOW + timedelta(days=days_left)).isoformat()}


class EntitlementTests(unittest.TestCase):
    def test_active_requires_future_expiry(self):
        self.assertTrue(subscription_is_active(sub("premium", 5), now=NOW))
        self.assertFalse(subscription_is_active(sub("premium", -1), now=NOW))
        self.assertFalse(subscription_is_active(
            {"active": True, "plan": "premium", "expires_at": None}, now=NOW))
        self.assertFalse(subscription_is_active(sub("premium", 5, active=False), now=NOW))
        self.assertFalse(subscription_is_active(sub("free", 5), now=NOW))

    def test_plan_gates(self):
        self.assertTrue(subscription_is_active(sub("vip", 5), now=NOW, required_plan="premium"))
        self.assertTrue(subscription_is_active(sub("vip", 5), now=NOW, required_plan="vip"))
        self.assertFalse(subscription_is_active(sub("premium", 5), now=NOW, required_plan="vip"))
        self.assertEqual(current_plan(sub("vip", 5), now=NOW), "vip")
        self.assertEqual(current_plan(sub("premium", 5), now=NOW), "premium")
        self.assertIsNone(current_plan(sub("vip", -5), now=NOW))

    def test_json_string_subscription(self):
        raw = json.dumps(sub("premium", 5))
        self.assertTrue(subscription_is_active(raw, now=NOW))


class RenewalTests(unittest.TestCase):
    def test_new_subscription_starts_now(self):
        self.assertEqual(compute_new_expiry(None, "premium", 30, now=NOW),
                         NOW + timedelta(days=30))
        self.assertEqual(compute_new_expiry(sub("premium", -2), "premium", 30, now=NOW),
                         NOW + timedelta(days=30))

    def test_renewal_extends_from_expiry(self):
        self.assertEqual(compute_new_expiry(sub("premium", 10), "premium", 30, now=NOW),
                         NOW + timedelta(days=40))

    def test_upgrade_converts_remaining_premium_time(self):
        # 10 Premium days left + 30 VIP days bought = VIP until now+40d.
        self.assertEqual(compute_new_expiry(sub("premium", 10), "vip", 30, now=NOW),
                         NOW + timedelta(days=40))

    def test_downgrade_is_refused(self):
        with self.assertRaises(ValueError):
            compute_new_expiry(sub("vip", 10), "premium", 30, now=NOW)


class PaymentValidationTests(unittest.TestCase):
    def test_valid_payment(self):
        ok, reason, plan, package, _ = validate_subscription_payment(
            "vip-1", "XTR", 500, SUBSCRIPTIONS, user={})
        self.assertTrue(ok)
        self.assertEqual((reason, plan, package["id"]), ("ok", "vip", 1))

    def test_rejects_wrong_currency_amount_and_payload(self):
        for payload, currency, amount in (
                ("vip-1", "USD", 500), ("vip-1", "XTR", 499),
                ("vip-99", "XTR", 500), ("nonsense", "XTR", 500),
                ("premium-x", "XTR", 100)):
            ok, *_ = validate_subscription_payment(
                payload, currency, amount, SUBSCRIPTIONS, user={})
            self.assertFalse(ok, (payload, currency, amount))

    def test_promo_price_accepted_and_consumed_once(self):
        user = {"promo_discount": 20, "promo_code": "SAVE20"}
        ok, *_ = validate_subscription_payment(
            "premium-2", "XTR", 200, SUBSCRIPTIONS, user=user)
        self.assertTrue(ok)
        package = SUBSCRIPTIONS["premium"]["packages"][1]
        self.assertTrue(promo_was_applied(200, package, user))
        self.assertFalse(promo_was_applied(250, package, user))

    def test_amount_mismatch_grants_after_payment_but_not_at_precheckout(self):
        ok, reason, *_ = validate_subscription_payment(
            "vip-1", "XTR", 450, SUBSCRIPTIONS, user={}, strict_amount=False)
        self.assertTrue(ok)
        self.assertEqual(reason, "amount_mismatch")


class PromoCancelTests(unittest.TestCase):
    def test_cancel_inputs(self):
        for text in ("Cancel", " cancel ", "❌ Cancel", "/cancel", "/premium"):
            self.assertTrue(is_promo_cancel(text), text)
        self.assertFalse(is_promo_cancel("SAVE20"))


class AgeGateTests(unittest.TestCase):
    def test_adult_requires_flag_and_age_18(self):
        self.assertTrue(adult_allowed({"adult": 1, "age": 18}))
        self.assertTrue(adult_allowed({"adult": True, "age": "30"}))
        self.assertFalse(adult_allowed({"adult": 1, "age": 17}))
        self.assertFalse(adult_allowed({"adult": 1, "age": 13}))
        self.assertFalse(adult_allowed({"adult": 0, "age": 30}))
        self.assertFalse(adult_allowed({"adult": 1}))
        self.assertFalse(adult_allowed(None))


class ReportTargetTests(unittest.TestCase):
    def test_current_partner_wins_over_last(self):
        user = {"in_chat": 222, "last_partner": 111}
        self.assertEqual(report_target(user, 999), 222)
        self.assertEqual(report_target({"in_chat": 0, "last_partner": 111}, 999), 111)
        self.assertEqual(report_target({"in_chat": 999, "last_partner": 0}, 999), 0)
        self.assertEqual(report_target({}, 999), 0)


class QueueStalenessTests(unittest.TestCase):
    def test_stale_entries(self):
        now_ts = NOW.timestamp()
        self.assertTrue(queue_entry_is_stale(now_ts - 301, now=now_ts))
        self.assertFalse(queue_entry_is_stale(now_ts - 60, now=now_ts))
        self.assertTrue(queue_entry_is_stale(None, now=now_ts))


class LanguageKeyTests(unittest.TestCase):
    def test_english_menu_and_new_keys_exist(self):
        en = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))
        flat = [btn for row in en["startbtn"] for btn in row]
        # Owner's menu: Find Partner, Find Girl/Guy, Hot Girls only.
        self.assertEqual(len(en["startbtn"]), 3)
        self.assertFalse(any("💎" in b for b in flat))
        self.assertIn("start", en["commands"])
        for section, key in (
                ("chat", "still_waiting"), ("chat", "link_no_partner"),
                ("promocode", "cancelled"), ("subscription", "btn_extend"),
                ("subscription", "btn_extend_vip"), ("report", "cancelled"),
                ("sexchat", "age_restricted")):
            self.assertIn(key, en[section], f"{section}.{key}")
        self.assertIn("about_rules", en)


if __name__ == "__main__":
    unittest.main()


class VipFilterTests(unittest.TestCase):
    def test_normalize_filters(self):
        self.assertEqual(normalize_vip_filters(None),
                         {"age_min": 0, "age_max": 0, "country": "", "gender": ""})
        self.assertEqual(
            normalize_vip_filters('{"age_min": 18, "age_max": 24, "country": "India"}'),
            {"age_min": 18, "age_max": 24, "country": "India", "gender": ""})
        # Unknown range / Earth degrade to "any".
        self.assertEqual(normalize_vip_filters(
            {"age_min": 13, "age_max": 17, "country": "Earth"}),
            {"age_min": 0, "age_max": 0, "country": "", "gender": ""})
        self.assertFalse(vip_filters_active({}))
        self.assertTrue(vip_filters_active({"country": "India"}))

    def test_age_ranges_never_target_minors(self):
        for age_min, age_max in VIP_AGE_RANGES:
            self.assertTrue(age_min == 0 or age_min >= 18, (age_min, age_max))

    def test_partner_matches_filters(self):
        f = {"age_min": 18, "age_max": 24, "country": "India"}
        self.assertTrue(partner_matches_filters({"age": 21, "country": "India"}, f))
        self.assertFalse(partner_matches_filters({"age": 30, "country": "India"}, f))
        self.assertFalse(partner_matches_filters({"age": 21, "country": "UK"}, f))
        # Unknown age/country never satisfies an active filter.
        self.assertFalse(partner_matches_filters({"country": "India"}, f))
        self.assertFalse(partner_matches_filters({"age": 21}, f))
        self.assertTrue(partner_matches_filters({"age": 15}, {}))
        self.assertTrue(partner_matches_filters(None, {}))
        # Gender filter (owner request 2026-12-18).
        gf = {"gender": "F"}
        self.assertTrue(vip_filters_active(gf))
        self.assertTrue(partner_matches_filters({"sex": "F"}, gf))
        self.assertFalse(partner_matches_filters({"sex": "M"}, gf))
        self.assertEqual(normalize_vip_filters({"gender": "x"})["gender"], "")


class PriorityChoiceTests(unittest.TestCase):
    def head(self, id_, waited, tier):
        return {"id": id_, "score": 1000 - waited, "tier": tier}

    def test_vip_jumps_fresh_normal_waiters(self):
        heads = [self.head(1, 80, "normal"), self.head(2, 5, "vip")]
        self.assertEqual(choose_candidate(heads, now=1000)["id"], 2)

    def test_aged_normal_waiter_goes_first(self):
        heads = [self.head(1, 91, "normal"), self.head(2, 5, "vip")]
        self.assertEqual(choose_candidate(heads, now=1000)["id"], 1)

    def test_oldest_within_tier_and_empty(self):
        heads = [self.head(1, 10, "vip"), self.head(2, 50, "vip")]
        self.assertEqual(choose_candidate(heads, now=1000)["id"], 2)
        heads = [self.head(1, 10, "normal"), self.head(2, 50, "normal")]
        self.assertEqual(choose_candidate(heads, now=1000)["id"], 2)
        self.assertIsNone(choose_candidate([], now=1000))


class PartnerInfoTests(unittest.TestCase):
    def test_adult_info_shown(self):
        self.assertEqual(partner_info({"sex": "F", "age": 23, "country": "India"}),
                         {"gender": "F", "age": 23, "country": "India"})

    def test_minor_age_never_disclosed(self):
        info = partner_info({"sex": "M", "age": 16, "country": "India"})
        self.assertIsNone(info["age"])
        self.assertEqual(partner_info({}),
                         {"gender": None, "age": None, "country": None})
        self.assertIsNone(partner_info({"country": "Earth"})["country"])


class ReconnectEligibilityTests(unittest.TestCase):
    def vip_user(self, **extra):
        user = {"subscription": sub("vip", 5), "in_chat": 0, "ban": {"active": False}}
        user.update(extra)
        return user

    def test_happy_path(self):
        ok, _ = reconnect_eligibility(self.vip_user(), {"in_chat": 0})
        self.assertTrue(ok)
        # Premium users can reconnect too (owner decision 2026-12-18).
        premium = {"subscription": sub("premium", 5), "in_chat": 0,
                   "ban": {"active": False}}
        ok, _ = reconnect_eligibility(premium, {"in_chat": 0})
        self.assertTrue(ok)

    def test_blocks(self):
        partner = {"in_chat": 0}
        cases = [
            ({"subscription": {}}, partner, {}, "not_paid"),
            (self.vip_user(in_chat=9), partner, {}, "in_chat"),
            (self.vip_user(), None, {}, "no_partner"),
            (self.vip_user(), {"in_chat": 9}, {}, "partner_busy"),
            (self.vip_user(), {"in_chat": 0, "ban": {"active": True}}, {}, "banned"),
            (self.vip_user(), partner, {"reported_either": True}, "reported"),
            (self.vip_user(), partner, {"pending": True}, "pending"),
            (self.vip_user(), partner, {"cooldown": True}, "cooldown"),
        ]
        for requester, partner_arg, kwargs, reason in cases:
            ok, got = reconnect_eligibility(requester, partner_arg, **kwargs)
            self.assertFalse(ok, reason)
            self.assertEqual(got, reason)


class VipLanguageKeyTests(unittest.TestCase):
    def test_vip_keys_exist_and_no_dead_claims(self):
        en = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))
        for key in ("btn_filters", "filters_title", "btn_no_filter_fallback",
                    "partner_info", "reconnect_offer", "reconnect_request",
                    "reconnect_sent", "reconnect_unavailable"):
            self.assertIn(key, en["vip"], f"vip.{key}")
        self.assertIn("reconnect", en["commands"])
        info_vip = en["subscription"]["info_vip"]
        self.assertNotIn("Maximum Visibility", info_vip)
        for claim in ("Priority Matching", "Age & Country Filters",
                      "VIP Badge", "Partner Info", "Reconnect"):
            self.assertIn(claim, info_vip)
        self.assertNotIn("X10", en["subscription"]["info"])
        self.assertNotIn("Translate", en["subscription"]["info"])


class DeadChatTests(unittest.TestCase):
    T = 1_700_000_000.0

    def test_threshold_is_30_minutes(self):
        self.assertEqual(DEAD_CHAT_SECONDS, 1800)

    def test_pair_key_order_independent(self):
        self.assertEqual(chat_pair_key(222, 111), "111:222")
        self.assertEqual(chat_pair_key(111, 222), "111:222")

    def test_active_chat_left_alone(self):
        self.assertIsNone(dead_chat_action(
            self.T, self.T + 1700, self.T + 1600, self.T + 1700,
            self.T + 1799))

    def test_inactivity_both_messaged(self):
        self.assertEqual(dead_chat_action(
            self.T, self.T + 600, self.T + 500, self.T + 600,
            self.T + 600 + 1800), "inactivity")

    def test_inactivity_neither_messaged_no_requeue(self):
        self.assertEqual(dead_chat_action(
            self.T, self.T, 0, 0, self.T + 1800), "inactivity")

    def test_silent_partner_requeues_active_side(self):
        # B messaged recently, A never did, 30 min since match.
        self.assertEqual(dead_chat_action(
            self.T, self.T + 1750, 0, self.T + 1750,
            self.T + 1800), "requeue_b")
        self.assertEqual(dead_chat_action(
            self.T, self.T + 1750, self.T + 1750, 0,
            self.T + 1800), "requeue_a")

    def test_both_long_silent_is_inactivity_not_requeue(self):
        # A never messaged; B messaged once at the start then went
        # silent too: no dead-loop requeue.
        self.assertEqual(dead_chat_action(
            self.T, self.T + 60, 0, self.T + 60,
            self.T + 60 + 1800), "inactivity")

    def test_missing_data_never_kills(self):
        self.assertIsNone(dead_chat_action(None, None, 0, 0, self.T))
        self.assertIsNone(dead_chat_action(0, 0, 0, 0, self.T + 99999))
        self.assertIsNone(dead_chat_action("x", "y", 0, 0, self.T))

    def test_dead_chat_strings_exist(self):
        en = json.loads((ROOT / "languages" / "en.json").read_text(encoding="utf-8"))
        self.assertIn("inactivity_ended", en["chat"])
        self.assertIn("partner_away_requeue", en["chat"])


class GiftTests(unittest.TestCase):
    def test_badge_levels(self):
        from logic import gift_badge
        self.assertIn("New", gift_badge(0))
        self.assertIn("Popular", gift_badge(10))
        self.assertIn("Hot", gift_badge(50))
        self.assertIn("Star", gift_badge(200))

    def test_parse_payload(self):
        from logic import parse_gift_payload
        self.assertEqual(parse_gift_payload("gift-rose-123"), ("rose", 123))
        self.assertEqual(parse_gift_payload("gift-rose-x"), (None, None))
        self.assertEqual(parse_gift_payload("premium-1"), (None, None))

    def test_eligibility_18_plus_both(self):
        from logic import gift_eligible
        self.assertTrue(gift_eligible({"age": 20}, {"age": 18}))
        self.assertFalse(gift_eligible({"age": 20}, {"age": 17}))
        self.assertFalse(gift_eligible({}, {"age": 30}))

    def test_top_gift_by_price(self):
        from logic import top_gift
        self.assertEqual(top_gift({"rose": 9, "crown": 1}), "crown")
        self.assertIsNone(top_gift({}))
