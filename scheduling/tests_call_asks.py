"""A lead asked for a call nobody could make (a Saturday, "call me now" after hours): if no call is booked within 30
minutes, Slack is told, with the chat's agent. A "yes" to the time Gemma suggested books it, and then no alert."""
from datetime import time as time_cls
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.utils import timezone

from contacts.models import Contact
from core.models import Organization, default_slack_events
from messaging.models import AIAssistantConfig, Conversation
from scheduling import tests_calls
from scheduling.call_asks import send_due_call_ask_alerts
from scheduling.models import CalendarEvent

ASKS_SATURDAY = "can they call me saturday 11 am"


class CallAskAlertTests(tests_calls.Base):
    # The weekend chat's setup and helpers (team calls Mon-Fri, 9 AM-6 PM), without running its tests again
    weekend = tests_calls.WeekendDayChatTests
    say, today, next_weekday, proposal = weekend.say, weekend.today, weekend.next_weekday, weekend.proposal

    def setUp(self):
        super().setUp()
        AIAssistantConfig.objects.create(organization=self.org, business_name="Pacific Test",
                                         mode=AIAssistantConfig.Mode.AUTO)
        self.org.call_days = [0, 1, 2, 3, 4]
        self.org.call_start, self.org.call_end = time_cls(9, 0), time_cls(18, 0)
        self.org.save()
        self.slacked = []
        p = patch("core.slack.notify", side_effect=lambda org, key, title, lines=(), *a, **k:
                  self.slacked.append((key, title, list(lines))))
        p.start()
        self.addCleanup(p.stop)

    def alerts(self):
        return [s for s in self.slacked if s[0] == "call_ask_unbooked"]

    def asks_for_saturday(self, conv):
        self.say(conv, None, ASKS_SATURDAY, "Sure, Saturday at 11!", read={"their_words": "saturday 11 am"})
        conv.refresh_from_db()

    def later(self, minutes):
        return timezone.now() + timedelta(minutes=minutes)

    def test_nothing_booked_tells_slack_after_30_minutes(self):
        conv = self.conv("CA", assigned=self.agent)
        self.asks_for_saturday(conv)
        self.assertIsNotNone(conv.call_ask_at)
        self.assertEqual(send_due_call_ask_alerts(self.later(29)), 0)            # still time to say yes
        self.assertEqual(send_due_call_ask_alerts(self.later(31)), 1)
        [(_, title, lines)] = self.alerts()
        self.assertIn("Maria Lopez wanted a call", title)
        self.assertIn("Sat", lines[0])
        self.assertIn("Gemma suggested", lines[0])
        self.assertEqual(lines[1], conv.contact.phone)
        self.assertIn("Aaron", lines[2])
        self.assertEqual(send_due_call_ask_alerts(self.later(60)), 0)            # once
        conv.refresh_from_db()
        self.assertIsNone(conv.call_ask_at)

    def test_yes_to_the_weekday_books_it_and_no_alert(self):
        conv = self.conv("CA", assigned=self.agent)
        self.asks_for_saturday(conv)
        self.say(conv, None, "yes", "Great!")
        self.assertTrue(CalendarEvent.objects.filter(conversation=conv).exists())
        self.assertEqual(send_due_call_ask_alerts(self.later(31)), 0)
        self.assertEqual(self.alerts(), [])

    def test_asking_again_restarts_the_wait(self):
        conv = self.conv("CA")
        self.asks_for_saturday(conv)
        first = conv.call_ask_at
        with patch("django.utils.timezone.now", return_value=first + timedelta(minutes=20)):
            self.asks_for_saturday(conv)
        self.assertEqual(send_due_call_ask_alerts(first + timedelta(minutes=31)), 0)
        self.assertEqual(send_due_call_ask_alerts(first + timedelta(minutes=51)), 1)
        self.assertIn("Not assigned yet", self.alerts()[0][2])

    @patch("scheduling.calls.can_call_now", return_value=(False, "our agents aren't available to call right now"))
    def test_call_me_now_when_nobody_can(self, _):
        conv = self.conv("CA")
        self.say(conv, None, "can you call me now?", "Sure, calling you now!")
        self.assertEqual(send_due_call_ask_alerts(self.later(31)), 1)
        self.assertIn("right now", self.alerts()[0][2][0])

    def test_not_for_a_closed_chat_or_an_opted_out_lead(self):
        closed, gone = self.conv("CA"), self.conv("CA")
        self.asks_for_saturday(closed)
        self.asks_for_saturday(gone)
        Conversation.objects.filter(pk=closed.pk).update(status=Conversation.Status.CLOSED)
        Contact.objects.filter(pk=gone.contact_id).update(sms_status=Contact.SMSStatus.OPTED_OUT)
        self.assertEqual(send_due_call_ask_alerts(self.later(31)), 0)
        self.assertFalse(Conversation.objects.filter(call_ask_at__isnull=False).exists())

    def test_a_time_we_can_call_is_just_booked(self):
        conv = self.conv("CA")
        monday = self.next_weekday(0)
        self.say(conv, None, f"call me monday {monday:%b} {monday.day} at 11 am", "Great!",
                 read={"date": monday.isoformat(), "time": "11:00", "day_said": True, "am_pm_said": True})
        conv.refresh_from_db()
        self.assertIsNone(conv.call_ask_at)

    def test_existing_workspaces_get_the_alert_unless_slack_is_off(self):
        on = Organization.objects.create(name="On", slug="ca-on", slack_events=["hot_lead"])
        off = Organization.objects.create(name="Off", slug="ca-off", slack_events=[])
        from django.apps import apps
        import_module("core.migrations.0025_slack_call_ask_unbooked").add_call_ask(apps, None)
        on.refresh_from_db()
        off.refresh_from_db()
        self.assertEqual((on.slack_events, off.slack_events), (["hot_lead", "call_ask_unbooked"], []))
        self.assertIn("call_ask_unbooked", default_slack_events())
