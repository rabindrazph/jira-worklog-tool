#!/usr/bin/env python3
"""Unit tests for the pure logic in jira_worklog.py (no network/subprocess calls)."""
import json
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

import jira_worklog as m


def ts(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


class TicketFromBranch(unittest.TestCase):
    def test_extracts_ticket(self):
        self.assertEqual(m.ticket_from_branch("feature/ZC-123-do-thing"), "ZC-123")

    def test_no_branch(self):
        self.assertIsNone(m.ticket_from_branch(None))

    def test_no_match(self):
        self.assertIsNone(m.ticket_from_branch("main"))

    def test_known_keys_accepts_valid_project(self):
        self.assertEqual(m.ticket_from_branch("ZC-123-fix", known_keys={"ZC"}), "ZC-123")

    def test_known_keys_rejects_unknown_project(self):
        self.assertIsNone(m.ticket_from_branch("release-FOO-123-hotfix", known_keys={"ZC"}))


class ResolveTicket(unittest.TestCase):
    def test_branch_wins_over_fallback(self):
        ticket, via_fallback = m.resolve_ticket(("ZC-1-fix",), None, "ZC-999")
        self.assertEqual(ticket, "ZC-1")
        self.assertFalse(via_fallback)

    def test_prior_branch_wins_over_fallback(self):
        # cur has no branch, prev does -- existing stickiness still beats fallback
        ticket, via_fallback = m.resolve_ticket((None, "ZC-1-fix"), None, "ZC-999")
        self.assertEqual(ticket, "ZC-1")
        self.assertFalse(via_fallback)

    def test_falls_back_when_no_branch_resolves(self):
        ticket, via_fallback = m.resolve_ticket((None, "main"), None, "ZC-999")
        self.assertEqual(ticket, "ZC-999")
        self.assertTrue(via_fallback)

    def test_no_fallback_configured_stays_unmatched(self):
        ticket, via_fallback = m.resolve_ticket((None, "main"), None, None)
        self.assertIsNone(ticket)
        self.assertFalse(via_fallback)


class GetSingleOpenAssignedTicket(unittest.TestCase):
    def test_exactly_one_issue_returns_its_key(self):
        with unittest.mock.patch.object(m, "jql_search", return_value=[{"key": "ZC-42"}]):
            self.assertEqual(m.get_single_open_assigned_ticket("https://x", "auth"), "ZC-42")

    def test_zero_issues_returns_none(self):
        with unittest.mock.patch.object(m, "jql_search", return_value=[]):
            self.assertIsNone(m.get_single_open_assigned_ticket("https://x", "auth"))

    def test_multiple_issues_ambiguous_returns_none(self):
        with unittest.mock.patch.object(m, "jql_search", return_value=[{"key": "ZC-1"}, {"key": "ZC-2"}]):
            self.assertIsNone(m.get_single_open_assigned_ticket("https://x", "auth"))

    def test_search_failure_returns_none(self):
        with unittest.mock.patch.object(m, "jql_search", return_value=None):
            self.assertIsNone(m.get_single_open_assigned_ticket("https://x", "auth"))


class LocalDate(unittest.TestCase):
    def test_matches_utc_when_no_offset_needed(self):
        # Just checks it round-trips through astimezone without error and
        # returns an ISO date string.
        d = m.local_date(ts("2026-11-24T12:00:00"))
        self.assertRegex(d, r"^\d{4}-\d{2}-\d{2}$")


class ParseBeforeArg(unittest.TestCase):
    def test_naive_timestamp_gets_local_tz(self):
        dt = m.parse_before_arg("2026-11-24T09:00:00")
        self.assertIsNotNone(dt.tzinfo)
        self.assertEqual(dt.replace(tzinfo=None), datetime(2026, 11, 24, 9, 0, 0))

    def test_aware_timestamp_keeps_its_offset(self):
        dt = m.parse_before_arg("2026-11-24T09:00:00+02:00")
        self.assertEqual(dt.utcoffset(), timedelta(hours=2))


class SplitAtCutoff(unittest.TestCase):
    def mkevent(self, t):
        return {"ts": ts(t), "branch": "ZC-1-fix", "role": "user", "text": None}

    def test_no_cutoff_keeps_everything_and_holds_back_nothing(self):
        events = [self.mkevent("2026-11-24T09:00:00"), self.mkevent("2026-11-24T10:00:00")]
        kept, held_back = m.split_at_cutoff(events, None)
        self.assertEqual(kept, events)
        self.assertEqual(held_back, [])

    def test_splits_on_cutoff_boundary_inclusive(self):
        events = [self.mkevent("2026-11-24T09:00:00"), self.mkevent("2026-11-24T10:00:00"),
                   self.mkevent("2026-11-24T11:00:00")]
        kept, held_back = m.split_at_cutoff(events, ts("2026-11-24T10:00:00"))
        self.assertEqual([e["ts"] for e in kept], [ts("2026-11-24T09:00:00"), ts("2026-11-24T10:00:00")])
        self.assertEqual([e["ts"] for e in held_back], [ts("2026-11-24T11:00:00")])


class ProcessSession(unittest.TestCase):
    def mkevent(self, t, branch, text=None):
        return {"ts": ts(t), "branch": branch, "role": "user", "text": text}

    def test_first_session_uses_min_floor(self):
        events = [self.mkevent("2026-11-24T09:00:00", "ZC-1-fix")]
        intervals, new_logged_until, stats = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5),
        )
        self.assertEqual(len(intervals), 1)
        self.assertEqual(intervals[0]["ticket"], "ZC-1")
        self.assertEqual(intervals[0]["minutes"], 5.0)
        self.assertEqual(new_logged_until, ts("2026-11-24T09:00:00"))

    def test_gap_capped(self):
        events = [
            self.mkevent("2026-11-24T09:00:00", "ZC-1-fix"),
            self.mkevent("2026-11-24T09:30:00", "ZC-1-fix"),
        ]
        intervals, _, stats = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5),
        )
        # first interval is the min-floor seed, second is the capped 30m gap -> 10m
        self.assertEqual([round(i["minutes"], 1) for i in intervals], [5.0, 10.0])

    def test_no_ticket_goes_to_unmatched(self):
        events = [
            self.mkevent("2026-11-24T09:00:00", "main"),
            self.mkevent("2026-11-24T09:05:00", "main"),
        ]
        intervals, _, stats = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5),
        )
        self.assertEqual(intervals, [])
        self.assertGreater(stats["unmatched_minutes"], 0)

    def test_resume_does_not_rebill_prior_events(self):
        events = [
            self.mkevent("2026-11-24T09:00:00", "ZC-1-fix"),
            self.mkevent("2026-11-24T09:05:00", "ZC-1-fix"),
            self.mkevent("2026-11-24T09:10:00", "ZC-1-fix"),
        ]
        logged_until = ts("2026-11-24T09:05:00")
        intervals, new_logged_until, _ = m.process_session(
            events, logged_until, timedelta(minutes=10), timedelta(minutes=5),
        )
        # only the gap from 09:05 -> 09:10 should bill, not the earlier ones
        self.assertEqual(len(intervals), 1)
        self.assertEqual(intervals[0]["minutes"], 5.0)
        self.assertEqual(new_logged_until, ts("2026-11-24T09:10:00"))

    def test_unknown_project_key_treated_as_unmatched(self):
        events = [self.mkevent("2026-11-24T09:00:00", "FOO-1-fix")]
        intervals, _, stats = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5), known_keys={"ZC"},
        )
        self.assertEqual(intervals, [])
        self.assertGreater(stats["unmatched_minutes"], 0)

    def test_falls_back_to_single_open_ticket_when_branch_missing(self):
        events = [
            self.mkevent("2026-11-24T09:00:00", "main"),
            self.mkevent("2026-11-24T09:05:00", "main"),
        ]
        intervals, _, stats = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5), fallback_ticket="ZC-999",
        )
        self.assertEqual(stats["unmatched_minutes"], 0)
        self.assertTrue(all(iv["ticket"] == "ZC-999" and iv["via_fallback"] for iv in intervals))

    def test_branch_still_wins_when_fallback_configured(self):
        events = [self.mkevent("2026-11-24T09:00:00", "ZC-1-fix")]
        intervals, _, _ = m.process_session(
            events, None, timedelta(minutes=10), timedelta(minutes=5), fallback_ticket="ZC-999",
        )
        self.assertEqual(intervals[0]["ticket"], "ZC-1")
        self.assertFalse(intervals[0]["via_fallback"])


class Aggregate(unittest.TestCase):
    def test_sums_minutes_across_sessions_same_day(self):
        intervals = [
            {"ticket": "ZC-1", "day": "2026-11-24", "minutes": 10.0, "prompts": [], "ts": ts("2026-11-24T09:00:00"), "session_key": "s1"},
            {"ticket": "ZC-1", "day": "2026-11-24", "minutes": 20.0, "prompts": [], "ts": ts("2026-11-24T10:00:00"), "session_key": "s2"},
        ]
        agg = m.aggregate(intervals)
        entry = agg[("ZC-1", "2026-11-24")]
        self.assertEqual(entry["minutes"], 30.0)
        self.assertEqual(entry["sessions"], {"s1", "s2"})

    def test_via_fallback_is_ored_across_intervals(self):
        intervals = [
            {"ticket": "ZC-1", "day": "2026-11-24", "minutes": 10.0, "prompts": [], "ts": ts("2026-11-24T09:00:00"), "via_fallback": False},
            {"ticket": "ZC-1", "day": "2026-11-24", "minutes": 20.0, "prompts": [], "ts": ts("2026-11-24T10:00:00"), "via_fallback": True},
        ]
        agg = m.aggregate(intervals)
        self.assertTrue(agg[("ZC-1", "2026-11-24")]["via_fallback"])

    def test_separate_days_stay_separate(self):
        intervals = [
            {"ticket": "ZC-1", "day": "2026-11-24", "minutes": 10.0, "prompts": [], "ts": ts("2026-11-24T09:00:00")},
            {"ticket": "ZC-1", "day": "2026-11-25", "minutes": 20.0, "prompts": [], "ts": ts("2026-11-25T09:00:00")},
        ]
        agg = m.aggregate(intervals)
        self.assertEqual(len(agg), 2)


class ApplyDailyCap(unittest.TestCase):
    def mkentry(self, day, minutes):
        return {"day": day, "minutes": minutes, "ticket": "ZC-1", "sessions": set(), "prompts": [], "ts": None}

    def test_no_scaling_under_cap(self):
        entries = [self.mkentry("2026-11-24", 60.0)]
        m.apply_daily_cap(entries, cap_hours=7)
        self.assertEqual(entries[0]["minutes"], 60.0)

    def test_scales_down_over_cap(self):
        entries = [self.mkentry("2026-11-24", 500.0)]
        m.apply_daily_cap(entries, cap_hours=7)
        self.assertEqual(entries[0]["minutes"], 420.0)

    def test_accounts_for_already_submitted(self):
        entries = [self.mkentry("2026-11-24", 120.0)]
        m.apply_daily_cap(entries, cap_hours=7, already_submitted={"2026-11-24": 400.0})
        self.assertAlmostEqual(entries[0]["minutes"], 20.0)

    def test_drops_to_zero_when_already_over_cap(self):
        entries = [self.mkentry("2026-11-24", 120.0)]
        m.apply_daily_cap(entries, cap_hours=7, already_submitted={"2026-11-24": 500.0})
        self.assertEqual(entries[0]["minutes"], 0.0)


class RoundMinutes(unittest.TestCase):
    def test_floors_to_minimum(self):
        self.assertEqual(m.round_minutes(0.2), 5)

    def test_rounds_to_nearest_five(self):
        self.assertEqual(m.round_minutes(12.0), 10)
        self.assertEqual(m.round_minutes(13.0), 15)


class RedactSensitive(unittest.TestCase):
    def test_redacts_token_assignment(self):
        self.assertIn("[REDACTED]", m.redact_sensitive("api_key: sk-abc123xyz"))

    def test_redacts_email(self):
        self.assertIn("[REDACTED_EMAIL]", m.redact_sensitive("reach me at foo@bar.com"))

    def test_redacts_aws_key(self):
        self.assertIn("[REDACTED_AWS_KEY]", m.redact_sensitive("key AKIAABCDEFGHIJKLMNOP"))

    def test_leaves_normal_text_alone(self):
        text = "Refactored the login handler to use app_user table."
        self.assertEqual(m.redact_sensitive(text), text)


class ValidateCredentials(unittest.TestCase):
    def test_valid_minimal_passes(self):
        m.validate_credentials({"base_url": "https://x", "email": "a@b.com", "api_token": "t"})

    def test_missing_required_key_exits(self):
        with self.assertRaises(SystemExit):
            m.validate_credentials({"email": "a@b.com", "api_token": "t"})

    def test_valid_alert_email_passes(self):
        m.validate_credentials({
            "base_url": "https://x", "email": "a@b.com", "api_token": "t",
            "alert_email": {"smtp_host": "smtp.x", "from_addr": "a@b.com", "to_addr": "c@d.com"},
        })

    def test_alert_email_not_dict_exits(self):
        with self.assertRaises(SystemExit):
            m.validate_credentials({
                "base_url": "https://x", "email": "a@b.com", "api_token": "t",
                "alert_email": "not-a-dict",
            })

    def test_alert_email_missing_subkey_exits(self):
        with self.assertRaises(SystemExit):
            m.validate_credentials({
                "base_url": "https://x", "email": "a@b.com", "api_token": "t",
                "alert_email": {"smtp_host": "smtp.x", "from_addr": "a@b.com"},
            })


class SendFailureAlert(unittest.TestCase):
    def test_noop_without_alert_email_configured(self):
        with unittest.mock.patch.object(m, "smtplib") as mock_smtplib:
            m.send_failure_alert({}, "subject", "body")
        mock_smtplib.SMTP.assert_not_called()

    def test_sends_via_smtp_when_configured(self):
        creds = {"alert_email": {
            "smtp_host": "smtp.example.com", "smtp_port": 587,
            "smtp_user": "me@example.com", "smtp_password": "secret",
            "from_addr": "me@example.com", "to_addr": "me@example.com",
        }}
        mock_server = unittest.mock.MagicMock()
        with unittest.mock.patch.object(m, "smtplib") as mock_smtplib:
            mock_smtplib.SMTP.return_value.__enter__.return_value = mock_server
            m.send_failure_alert(creds, "subject", "body")
        mock_smtplib.SMTP.assert_called_once_with("smtp.example.com", 587, timeout=30)
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("me@example.com", "secret")
        mock_server.send_message.assert_called_once()

    def test_skips_login_without_smtp_user(self):
        creds = {"alert_email": {"smtp_host": "smtp.example.com", "from_addr": "a@b.com", "to_addr": "c@d.com"}}
        mock_server = unittest.mock.MagicMock()
        with unittest.mock.patch.object(m, "smtplib") as mock_smtplib:
            mock_smtplib.SMTP.return_value.__enter__.return_value = mock_server
            m.send_failure_alert(creds, "subject", "body")
        mock_server.login.assert_not_called()

    def test_smtp_failure_does_not_raise(self):
        creds = {"alert_email": {"smtp_host": "x", "from_addr": "a@b.com", "to_addr": "c@d.com"}}
        with unittest.mock.patch.object(m, "smtplib") as mock_smtplib:
            mock_smtplib.SMTP.side_effect = OSError("boom")
            m.send_failure_alert(creds, "subject", "body")  # must not raise


class SendSlackNotification(unittest.TestCase):
    def test_noop_without_webhook_configured(self):
        with unittest.mock.patch.object(m.urllib.request, "urlopen") as mock_urlopen:
            m.send_slack_notification({}, "hello")
        mock_urlopen.assert_not_called()

    def test_posts_json_payload_to_webhook(self):
        creds = {"slack_webhook_url": "https://hooks.slack.com/services/x"}
        with unittest.mock.patch.object(m.urllib.request, "urlopen") as mock_urlopen:
            mock_urlopen.return_value.__enter__.return_value = unittest.mock.MagicMock()
            m.send_slack_notification(creds, "hello")
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://hooks.slack.com/services/x")
        self.assertEqual(json.loads(req.data), {"text": "hello"})

    def test_webhook_failure_does_not_raise(self):
        creds = {"slack_webhook_url": "https://hooks.slack.com/services/x"}
        with unittest.mock.patch.object(m.urllib.request, "urlopen", side_effect=OSError("boom")):
            m.send_slack_notification(creds, "hello")  # must not raise


class NotifyFailure(unittest.TestCase):
    def test_fans_out_to_both_channels(self):
        creds = {
            "alert_email": {"smtp_host": "x", "from_addr": "a@b.com", "to_addr": "c@d.com"},
            "slack_webhook_url": "https://hooks.slack.com/services/x",
        }
        with unittest.mock.patch.object(m, "send_failure_alert") as mock_email, \
             unittest.mock.patch.object(m, "send_slack_notification") as mock_slack:
            m.notify_failure(creds, "subject", "body")
        mock_email.assert_called_once_with(creds, "subject", "body")
        mock_slack.assert_called_once()
        self.assertIn("subject", mock_slack.call_args[0][1])
        self.assertIn("body", mock_slack.call_args[0][1])


if __name__ == "__main__":
    unittest.main()
