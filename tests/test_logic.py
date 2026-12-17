import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from logic import (
    adult_allowed,
    compute_new_expiry,
    current_plan,
    is_promo_cancel,
    promo_was_applied,
    queue_entry_is_stale,
    report_target,
    subscription_is_active,
    validate_subscription_payment,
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
        self.assertTrue(any("💎" in b for b in flat))
        self.assertTrue(any("👑 VIP" in b for b in flat))
        self.assertTrue(any("❓" in b for b in flat))
        for section, key in (
                ("chat", "still_waiting"), ("chat", "link_no_partner"),
                ("promocode", "cancelled"), ("subscription", "btn_extend"),
                ("subscription", "btn_extend_vip"), ("report", "cancelled"),
                ("sexchat", "age_restricted")):
            self.assertIn(key, en[section], f"{section}.{key}")
        self.assertIn("about_rules", en)


if __name__ == "__main__":
    unittest.main()
