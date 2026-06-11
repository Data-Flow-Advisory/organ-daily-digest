"""Test suite for the daily-digest dispatch decision organ.

Verifies the pure-function contract: deterministic (given now_utc), no side
effects, handles empty state, returns the required {output, rationale,
self_metric} shape with a confidence in [0, 1].
"""
import unittest

from organ import decide, is_subscription_due

# A fixed reference instant so every test is deterministic. 09:30 UTC.
NOW = "2026-06-11T09:30:00+00:00"
CTX = {"now_utc": NOW}


def _sub(**overrides):
    base = {
        "id": 1,
        "scope": "global_activity",
        "recipient_email": "ops@example.com",
        "enabled": True,
        "timezone": "UTC",
        "send_time_local": "09:00",
        "last_sent_at": None,
    }
    base.update(overrides)
    return base


class TestOrganSignature(unittest.TestCase):
    def test_decide_returns_correct_shape(self):
        result = decide({"subscriptions": [_sub()]}, CTX)
        self.assertIn("output", result)
        self.assertIn("rationale", result)
        self.assertIn("self_metric", result)
        self.assertIsInstance(result["output"], dict)
        self.assertIsInstance(result["rationale"], str)
        self.assertIsInstance(result["self_metric"], dict)

    def test_self_metric_has_confidence(self):
        result = decide({"subscriptions": [_sub()]}, CTX)
        conf = result["self_metric"]["confidence"]
        self.assertIsInstance(conf, (int, float))
        self.assertGreaterEqual(conf, 0.0)
        self.assertLessEqual(conf, 1.0)

    def test_output_has_required_fields(self):
        out = decide({"subscriptions": [_sub()]}, CTX)["output"]
        for key in ("due", "skipped", "overall", "summary", "now_utc"):
            self.assertIn(key, out)
        self.assertIn(out["overall"], ["due", "idle", "unknown"])
        self.assertIsInstance(out["due"], list)
        self.assertIsInstance(out["skipped"], list)


class TestEmptyState(unittest.TestCase):
    def test_empty_dict_state(self):
        result = decide({}, CTX)
        self.assertEqual(result["output"]["overall"], "unknown")
        self.assertEqual(result["output"]["due"], [])
        self.assertEqual(result["output"]["summary"]["subscriptions"], 0)
        self.assertGreaterEqual(result["self_metric"]["confidence"], 0.1)
        self.assertLessEqual(result["self_metric"]["confidence"], 0.5)

    def test_empty_list_state(self):
        result = decide([], CTX)
        self.assertEqual(result["output"]["overall"], "unknown")

    def test_none_ish_state_does_not_crash(self):
        for bad in ({}, [], {"subscriptions": None}, {"subscriptions": "x"}):
            result = decide(bad, CTX)
            self.assertIsInstance(result, dict)
            self.assertEqual(result["output"]["summary"]["subscriptions"], 0)


class TestDueLogic(unittest.TestCase):
    def test_never_sent_after_send_time_is_due(self):
        result = decide({"subscriptions": [_sub(last_sent_at=None)]}, CTX)
        self.assertEqual(result["output"]["overall"], "due")
        self.assertEqual(result["output"]["due"][0]["reason"], "never_sent")

    def test_before_send_time_is_skipped(self):
        # send_time 10:00 but now is 09:30 local UTC
        result = decide({"subscriptions": [_sub(send_time_local="10:00")]}, CTX)
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(
            result["output"]["skipped"][0]["reason"], "before_send_time"
        )

    def test_already_sent_today_is_skipped(self):
        result = decide(
            {"subscriptions": [_sub(last_sent_at="2026-06-11T09:05:00")]}, CTX
        )
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(
            result["output"]["skipped"][0]["reason"], "already_sent_today"
        )

    def test_sent_yesterday_is_due(self):
        result = decide(
            {"subscriptions": [_sub(last_sent_at="2026-06-10T09:05:00")]}, CTX
        )
        self.assertEqual(result["output"]["overall"], "due")
        self.assertEqual(result["output"]["due"][0]["reason"], "new_local_day")

    def test_disabled_is_skipped(self):
        result = decide({"subscriptions": [_sub(enabled=False)]}, CTX)
        self.assertEqual(result["output"]["overall"], "idle")
        self.assertEqual(result["output"]["skipped"][0]["reason"], "disabled")

    def test_enabled_defaults_false_when_missing(self):
        sub = _sub()
        del sub["enabled"]
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(result["output"]["skipped"][0]["reason"], "disabled")


class TestTimezoneProjection(unittest.TestCase):
    """The bug the source comment warns about: a UTC send must be projected
    into the recipient's tz before comparing local dates."""

    def test_sydney_late_utc_send_counts_as_today_locally(self):
        # now = 2026-06-11 09:30 UTC = 2026-06-11 19:30 in Sydney (AEST +10).
        # last_sent at 2026-06-10 23:00 UTC = 2026-06-11 09:00 Sydney →
        # already sent *today* in Sydney, so NOT due.
        sub = _sub(
            timezone="Australia/Sydney",
            send_time_local="08:00",
            last_sent_at="2026-06-10T23:00:00",
        )
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(
            result["output"]["skipped"][0]["reason"], "already_sent_today"
        )

    def test_london_recipient_before_local_send_time(self):
        # now 09:30 UTC = 10:30 BST in London (summer). send_time 11:00 →
        # before send time, skipped.
        sub = _sub(timezone="Europe/London", send_time_local="11:00")
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(
            result["output"]["skipped"][0]["reason"], "before_send_time"
        )


class TestMalformedRecords(unittest.TestCase):
    def test_bad_timezone_falls_back_to_utc_and_flags(self):
        sub = _sub(timezone="Mars/Olympus_Mons")
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(result["output"]["summary"]["malformed"], 1)
        # Still evaluated (UTC fallback): never sent + after 09:00 → due.
        self.assertEqual(result["output"]["overall"], "due")

    def test_bad_send_time_defaults_to_0900_and_flags(self):
        sub = _sub(send_time_local="not-a-time")
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(result["output"]["summary"]["malformed"], 1)
        # default 09:00, now 09:30 → due.
        self.assertEqual(result["output"]["due"][0]["reason"], "never_sent")

    def test_unparseable_last_sent_does_not_resend(self):
        sub = _sub(last_sent_at="garbage")
        result = decide({"subscriptions": [sub]}, CTX)
        self.assertEqual(result["output"]["summary"]["malformed"], 1)
        self.assertEqual(
            result["output"]["skipped"][0]["reason"], "malformed_record"
        )

    def test_malformed_reduces_confidence(self):
        clean = decide({"subscriptions": [_sub()]}, CTX)
        dirty = decide(
            {"subscriptions": [_sub(timezone="Nowhere/Nope")]}, CTX
        )
        self.assertLess(
            dirty["self_metric"]["confidence"],
            clean["self_metric"]["confidence"],
        )


class TestDeterminism(unittest.TestCase):
    def test_same_input_same_output(self):
        state = {"subscriptions": [
            _sub(id=3, scope="ypz_operations", last_sent_at="2026-06-10T09:00:00"),
            _sub(id=1, scope="global_activity", send_time_local="10:00"),
            _sub(id=2, scope="property_business_activity"),
        ]}
        r1 = decide(state, CTX)
        r2 = decide(state, CTX)
        self.assertEqual(r1, r2)

    def test_due_order_is_stable_by_id(self):
        state = {"subscriptions": [
            _sub(id=9), _sub(id=2), _sub(id=5),
        ]}
        result = decide(state, CTX)
        ids = [d["id"] for d in result["output"]["due"]]
        self.assertEqual(ids, sorted(ids))


class TestConfidence(unittest.TestCase):
    def test_high_with_deterministic_now_and_clean(self):
        result = decide({"subscriptions": [_sub(), _sub(id=2)]}, CTX)
        self.assertGreater(result["self_metric"]["confidence"], 0.8)

    def test_lower_without_now_utc(self):
        with_now = decide({"subscriptions": [_sub()]}, CTX)
        without_now = decide({"subscriptions": [_sub()]}, {})
        self.assertLessEqual(
            without_now["self_metric"]["confidence"],
            with_now["self_metric"]["confidence"],
        )


class TestRationale(unittest.TestCase):
    def test_rationale_nonempty(self):
        result = decide({"subscriptions": [_sub()]}, CTX)
        self.assertGreater(len(result["rationale"]), 10)

    def test_rationale_mentions_due_when_due(self):
        result = decide({"subscriptions": [_sub()]}, CTX)
        self.assertIn("DUE", result["rationale"].upper())

    def test_rationale_mentions_idle_when_none_due(self):
        result = decide({"subscriptions": [_sub(enabled=False)]}, CTX)
        self.assertIn("IDLE", result["rationale"].upper())


class TestDecisionShape(unittest.TestCase):
    def test_due_decision_fields(self):
        result = decide({"subscriptions": [_sub()]}, CTX)
        d = result["output"]["due"][0]
        for field in ("id", "scope", "recipient_email", "due", "reason"):
            self.assertIn(field, d)
        self.assertTrue(d["due"])
        self.assertIn(d["reason"], ("never_sent", "new_local_day"))


class TestWrapper(unittest.TestCase):
    def test_is_subscription_due_true(self):
        self.assertTrue(is_subscription_due(_sub(), now_utc=NOW))

    def test_is_subscription_due_false_when_disabled(self):
        self.assertFalse(is_subscription_due(_sub(enabled=False), now_utc=NOW))

    def test_is_subscription_due_false_before_send_time(self):
        self.assertFalse(
            is_subscription_due(_sub(send_time_local="23:00"), now_utc=NOW)
        )


class TestMixedFleet(unittest.TestCase):
    def test_realistic_three_subscription_mix(self):
        state = {"subscriptions": [
            # Due: never sent, after send time.
            _sub(id=1, scope="global_activity"),
            # Skipped: already sent today.
            _sub(id=2, scope="ypz_operations",
                 last_sent_at="2026-06-11T08:00:00"),
            # Skipped: before send time.
            _sub(id=3, scope="property_business_activity",
                 send_time_local="18:00"),
        ]}
        result = decide(state, CTX)
        self.assertEqual(result["output"]["summary"]["due"], 1)
        self.assertEqual(result["output"]["summary"]["skipped"], 2)
        self.assertEqual(result["output"]["overall"], "due")


if __name__ == "__main__":
    unittest.main()
