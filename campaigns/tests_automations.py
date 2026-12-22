"""Automations: yearly texts on a date column of each contact's (birthday, policy expiration...), once a year, with the
campaign rules. Also: names typed in lowercase/capitals are written properly in texts."""
import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone

from campaigns import automations as auto
from campaigns.models import Automation, AutomationSend, AutomationStep
from campaigns.services import render_campaign_message
from contacts.models import Contact, ContactField, ContactList
from contacts.utils import proper_name
from core.models import Organization, User
from messaging.models import Message, PhoneNumber

LA = ZoneInfo("America/Los_Angeles")
WEDNESDAY_1030 = datetime(2027, 1, 6, 10, 30, tzinfo=LA)
BIRTHDAY_TEXT = auto.DEFAULT_AUTOMATIONS[0]["steps"][0][1]
RENEWAL_TEXT = auto.DEFAULT_AUTOMATIONS[1]["steps"][0][1]


def quote(**policies):
    """A quote request (the vendor data kept in "detail") with these policies' expiration {"year", "month"}."""
    return json.dumps({k: {"insuranceExpiration": v} for k, v in policies.items()})


@override_settings(MESSAGING_PROVIDER="fake", AI_CLIENT="fake")            # never real texts in tests
class AutomationTestCase(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific Test", slug="pacific-auto", timezone="America/Los_Angeles")
        self.owner = User.objects.create_user(email="owner@auto.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.agent = User.objects.create_user(email="agent@auto.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT)
        self.number = PhoneNumber.objects.create(organization=self.org, e164="+16505550199", is_active=True)
        self.n = 0

    def contact(self, consent=Contact.SMSStatus.OPTED_IN, first_name="maria", **fields):
        self.n += 1
        return Contact.objects.create(organization=self.org, phone=f"+1650555{2000 + self.n}", first_name=first_name,
                                      sms_status=consent, custom_fields={"state": "CA", **fields})

    def automation(self, date_field="birthdate", days_before=0, send_time=time(10, 0), template=None, steps=None,
                   **extra):
        """An automation that's on, with one text (days_before + template), or `steps` [(days_before, text), ...]."""
        template = template or (BIRTHDAY_TEXT if "birth" in date_field else RENEWAL_TEXT)
        a = Automation.objects.create(organization=self.org, name="Test", date_field=date_field, send_time=send_time,
                                      is_active=True, created_by=self.owner, **extra)
        for days, text in steps or [(days_before, template)]:
            AutomationStep.objects.create(automation=a, days_before=days, message_template=text)
        return a

    def sent_texts(self, contact):
        return list(Message.objects.filter(conversation__contact=contact, sender_type=Message.SenderType.CAMPAIGN)
                    .values_list("body", flat=True))


class ReadingDatesTests(AutomationTestCase):
    def test_the_date_in_the_chosen_column(self):
        c = self.contact(birthdate="12/11/1965", policy_expiration="2027-06-15", renewal="06/2027", city="Fresno",
                         detail=json.dumps({"person": {"birthDate": "03/01/1964"},
                                            "autoPolicy": {"insuranceExpiration": {"year": 2027, "month": 9}},
                                            "homePolicy": {"insuranceExpiration": {"year": 2027, "month": 3}}}))
        self.assertEqual(auto.date_of(c, "birthdate"), (date(1965, 12, 11), True))
        self.assertEqual(auto.date_of(c, "policy_expiration"), (date(2027, 6, 15), True))
        self.assertEqual(auto.date_of(c, "renewal"), (date(2027, 6, 1), False))          # month only: the 1st
        self.assertEqual(auto.date_of(c, auto.QUOTE_BIRTH_DATE), (date(1964, 3, 1), True))
        self.assertEqual(auto.date_of(c, auto.QUOTE_POLICY_EXPIRATION), (date(2027, 3, 1), False))   # the soonest
        self.assertIsNone(auto.date_of(c, "city"))
        self.assertIsNone(auto.date_of(c, "nothing_here"))

    def test_which_columns_hold_dates(self):
        ContactField.objects.create(organization=self.org, key="policy_expiration", label="Policy expiration")
        self.contact(birthdate="12/11/1965", policy_expiration="2027-06-15", zip_code="94030",
                     detail=quote(autoPolicy={"year": 2027, "month": 3}))
        self.contact(birthdate="01/04/1996", zip_code="94031")
        self.contact(consent=Contact.SMSStatus.OPTED_OUT, birthdate="05/09/1963")          # not counted
        columns = {c["key"]: c for c in auto.date_columns(self.org)}
        self.assertEqual(set(columns), {"birthdate", "policy_expiration", auto.QUOTE_POLICY_EXPIRATION})
        self.assertEqual((columns["birthdate"]["count"], columns["birthdate"]["kind"]), (2, "birthday"))
        self.assertEqual((columns["policy_expiration"]["label"], columns["policy_expiration"]["kind"]),
                         ("Policy expiration", "renewal"))
        self.assertEqual(columns[auto.QUOTE_POLICY_EXPIRATION]["label"], "Policy Expiration · quote request")
        self.assertIn("city_moved_in", {c["key"] for c in auto.date_columns(self.org, keep="city_moved_in")})

    def test_which_day_it_goes_out(self):
        birthday = self.automation()
        c = self.contact(birthdate="01/06/1990")
        self.assertEqual(auto.occasion_due(birthday, c, date(2027, 1, 6)), date(2027, 1, 6))
        self.assertIsNone(auto.occasion_due(birthday, c, date(2027, 1, 5)))
        leap = self.contact(birthdate="02/29/1992")
        self.assertEqual(auto.occasion_due(birthday, leap, date(2027, 2, 28)), date(2027, 2, 28))   # not a leap year
        renewal = self.automation(auto.QUOTE_POLICY_EXPIRATION, days_before=30)
        march = self.contact(detail=quote(autoPolicy={"year": 2027, "month": 3}))
        self.assertEqual(auto.occasion_due(renewal, march, date(2027, 1, 30), 30), date(2027, 3, 1))
        past = self.contact(detail=quote(autoPolicy={"year": 2026, "month": 2}))
        self.assertEqual(auto.occasion_due(renewal, past, date(2027, 1, 2), 30), date(2027, 2, 1))   # yearly
        exact = self.automation("policy_expiration", days_before=30)
        later = self.contact(policy_expiration="2028-02-15")
        self.assertIsNone(auto.occasion_due(exact, later, date(2027, 1, 16), 30))                # not a year early


class SendingTests(AutomationTestCase):
    def test_a_birthday_text_goes_out_once_at_its_time(self):
        birthday = self.automation()
        maria = self.contact(birthdate="01/06/1990")
        self.contact(birthdate="01/07/1990")                                  # tomorrow: not yet
        self.assertEqual(auto.run_automations(WEDNESDAY_1030.replace(hour=9)), 0)   # lined up, but 10 AM not yet
        self.assertEqual(AutomationSend.objects.get(contact=maria).status, AutomationSend.Status.PENDING)
        self.assertEqual(auto.run_automations(WEDNESDAY_1030), 1)
        [text] = self.sent_texts(maria)
        self.assertTrue(text.startswith("Happy birthday, Maria! Wishing you a wonderful year ahead from all of us "
                                        "at Pacific Test."))                  # "maria" written properly
        self.assertIn("Reply STOP to opt out", text)
        row = AutomationSend.objects.get(contact=maria)
        self.assertEqual((row.status, row.occasion, row.message.body), (AutomationSend.Status.SENT, date(2027, 1, 6), text))
        birthday.last_scan_at = None
        birthday.save()
        self.assertEqual(auto.run_automations(WEDNESDAY_1030 + timedelta(hours=2)), 0)    # once a year
        self.assertEqual(len(self.sent_texts(maria)), 1)

    def test_only_opted_in_contacts(self):
        self.automation()
        out = self.contact(consent=Contact.SMSStatus.OPTED_OUT, birthdate="01/06/1990")
        unknown = self.contact(consent=Contact.SMSStatus.UNKNOWN, birthdate="01/06/1990")
        auto.run_automations(WEDNESDAY_1030)
        self.assertFalse(AutomationSend.objects.filter(contact__in=[out, unknown]).exists())
        self.assertEqual(self.sent_texts(out) + self.sent_texts(unknown), [])

    def test_turned_off_sends_nothing(self):
        birthday = self.automation()
        Automation.objects.filter(pk=birthday.pk).update(is_active=False)
        self.contact(birthdate="01/06/1990")
        self.assertEqual(auto.run_automations(WEDNESDAY_1030), 0)
        self.assertFalse(AutomationSend.objects.exists())

    def test_texting_hours_and_a_missed_day(self):
        early = self.automation(send_time=time(7, 0))                          # too early: waits for texting hours
        maria = self.contact(birthdate="01/06/1990")
        auto.run_automations(WEDNESDAY_1030.replace(hour=7, minute=30))
        self.assertEqual(AutomationSend.objects.get(contact=maria).status, AutomationSend.Status.PENDING)
        auto.send_due(early, WEDNESDAY_1030.replace(hour=8, minute=30))        # federal OK, but California is 9-9
        self.assertEqual(AutomationSend.objects.get(contact=maria).status, AutomationSend.Status.PENDING)
        auto.send_due(early, WEDNESDAY_1030.replace(hour=9, minute=5))
        self.assertEqual(AutomationSend.objects.get(contact=maria).status, AutomationSend.Status.SENT)
        missed = self.contact(birthdate="01/05/1990")
        AutomationSend.objects.create(automation=early, step=early.steps.get(), contact=missed,
                                      occasion=date(2027, 1, 5), send_on=date(2027, 1, 5))
        auto.send_due(early, WEDNESDAY_1030)
        row = AutomationSend.objects.get(contact=missed)
        self.assertEqual(row.status, AutomationSend.Status.SKIPPED)
        self.assertIn("day passed", row.skip_reason)
        self.assertEqual(self.sent_texts(missed), [])                          # no late birthday wishes

    def test_month_and_date_tags(self):
        self.automation(auto.QUOTE_POLICY_EXPIRATION, days_before=30)
        by_month = self.contact(detail=quote(autoPolicy={"year": 2027, "month": 2}))
        auto.run_automations(WEDNESDAY_1030.replace(day=2))                    # Jan 2 = 30 days before Feb 1
        self.assertIn("Your policy renews in February.", self.sent_texts(by_month)[0])
        exact = self.automation("policy_expiration", days_before=10, template="Renews on {{ date }} ({{ month }})")
        by_day = self.contact(policy_expiration="2027-01-16")
        auto.run_automations(WEDNESDAY_1030)                                   # Jan 6 = 10 days before Jan 16
        self.assertTrue(self.sent_texts(by_day)[0].startswith("Renews on January 16 (January)"))
        self.assertEqual(AutomationSend.objects.get(contact=by_day).automation, exact)

    def test_a_test_phone_gets_it_at_any_hour_and_nobody_else_does(self):
        self.automation()
        mine, theirs = self.contact(birthdate="01/06/1990"), self.contact(birthdate="01/06/1990")
        with override_settings(TEST_NUMBERS=[mine.phone]):
            auto.run_automations(WEDNESDAY_1030.replace(hour=1))              # 1 AM in California
        self.assertEqual(len(self.sent_texts(mine)), 1)
        self.assertEqual(self.sent_texts(theirs), [])
        self.assertEqual(AutomationSend.objects.get(contact=theirs).status, AutomationSend.Status.PENDING)

    def test_only_contacts_in_its_lists(self):
        birthday = self.automation()
        mine, theirs = self.contact(birthdate="01/06/1990"), self.contact(birthdate="01/06/1990")
        just_me = ContactList.objects.create(organization=self.org, name="My test phone")
        just_me.contacts.add(mine)
        birthday.lists.add(just_me)
        auto.run_automations(WEDNESDAY_1030)
        self.assertEqual(len(self.sent_texts(mine)), 1)
        self.assertEqual(self.sent_texts(theirs), [])
        self.assertEqual(auto.coverage(birthday), 1)

    def test_whos_coming_up(self):
        birthday = self.automation()
        self.contact(birthdate="01/08/1990")
        self.contact(birthdate="03/01/1990")
        rows, total = auto.upcoming(birthday, days=30, now=WEDNESDAY_1030)
        self.assertEqual((total, rows[0]["send_on"], rows[0]["in_days"]), (1, date(2027, 1, 8), 2))
        self.assertEqual(auto.coverage(birthday), 2)


class PagesTests(AutomationTestCase):
    def test_the_page_starts_with_two_automations_off_on_the_right_columns(self):
        self.contact(birthdate="12/11/1965", detail=quote(autoPolicy={"year": 2027, "month": 3}))
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/automations/")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(sorted(Automation.objects.filter(organization=self.org).values_list("name", "date_field", "is_active")),
                         [("Birthday wishes", "birthdate", False),
                          ("Policy renewal reminder", auto.QUOTE_POLICY_EXPIRATION, False)])
        renewal = Automation.objects.get(organization=self.org, name="Policy renewal reminder")
        self.assertEqual([st.days_before for st in renewal.steps.all()], [30, 7, 0])
        self.assertContains(page, "Policy Expiration · quote request")
        self.assertContains(self.client.get("/campaigns/"), "⚡ Automations")
        self.client.force_login(self.agent)                                  # agents don't see automations
        self.assertRedirects(self.client.get("/campaigns/automations/"), "/dashboard/", fetch_redirect_response=False)

    def test_only_owners_and_admins_change_them(self):
        self.client.force_login(self.agent)
        self.assertEqual(self.client.get("/campaigns/automations/new/").status_code, 302)
        a = self.automation()
        was_active = a.is_active
        r = self.client.post(f"/campaigns/automations/{a.id}/action/", {"action": "toggle"},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.status_code, 403)
        a.refresh_from_db()
        self.assertEqual(a.is_active, was_active)                            # the toggle did nothing

    def test_the_form_offers_the_date_columns(self):
        self.contact(birthdate="12/11/1965", policy_expiration="2027-06-15", city="Fresno")
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/automations/new/").content.decode()
        self.assertIn('name="date_field"', page)
        self.assertIn('value="policy_expiration"', page)
        self.assertNotIn('value="city"', page)
        self.assertNotIn("What it's for", page)

    def test_create_toggle_and_delete(self):
        clients = ContactList.objects.create(organization=self.org, name="Clients")
        self.contact(policy_expiration="2027-06-15")
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/automations/new/", {
            "name": "Renewal - 60 days", "date_field": "policy_expiration", "send_time": "11:30", "is_active": "on",
            "step_days": ["60"], "step_message": ["Hi {{ first_name }}, your policy renews on {{ date }}!"],
            "lists": [clients.id]})
        self.assertRedirects(r, "/campaigns/automations/", fetch_redirect_response=False)
        a = Automation.objects.get(name="Renewal - 60 days")
        self.assertEqual((a.date_field, a.send_time, a.is_active, a.stop_on_reply, a.created_by),
                         ("policy_expiration", time(11, 30), True, False, self.owner))
        self.assertEqual([(st.days_before, st.message_template) for st in a.steps.all()],
                         [(60, "Hi {{ first_name }}, your policy renews on {{ date }}!")])
        self.assertEqual(list(a.lists.all()), [clients])
        self.assertContains(self.client.get("/campaigns/automations/"), "Only: Clients")
        self.client.post(f"/campaigns/automations/{a.id}/action/", {"action": "toggle"})
        a.refresh_from_db()
        self.assertFalse(a.is_active)
        self.client.post(f"/campaigns/automations/{a.id}/action/", {"action": "delete"})
        self.assertFalse(Automation.objects.filter(pk=a.pk).exists())

    def test_it_checks_what_you_typed(self):
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/automations/new/", {"name": "", "date_field": "city", "send_time": "23:00",
                                                             "step_days": ["200"], "step_message": [""]})
        self.assertEqual(r.status_code, 200)
        for error in ("Give it a name.", "Choose the column with the date.", "Text 1: use 0 (on the date) to 90 days",
                      "Pick a time between 8:00 AM and 8:00 PM"):
            self.assertContains(r, error)
        self.assertFalse(Automation.objects.filter(organization=self.org, name="").exists())

    def test_another_workspace_cant_see_it(self):
        a = self.automation()
        other = Organization.objects.create(name="Other", slug="other-auto")
        outsider = User.objects.create_user(email="x@other-auto.test", password="pw-123456789", organization=other,
                                            role=User.Role.OWNER)
        self.client.force_login(outsider)
        self.assertEqual(self.client.get(f"/campaigns/automations/{a.id}/").status_code, 404)

    def test_send_test_fills_in_the_date(self):
        me = self.contact(detail=quote(autoPolicy={"year": 2027, "month": 3}))
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/test-send/", {
            "message_template": "Your policy renews in {{ month }}.", "to_phone": me.phone, "confirm_own": "1",
            "automation_date_field": auto.QUOTE_POLICY_EXPIRATION, "days_before": "30"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("Your policy renews in March.", self.sent_texts(me)[0])


class ProperNamesTests(AutomationTestCase):
    def test_names_typed_in_lowercase_or_capitals(self):
        for typed, written in (("john", "John"), ("JOHN", "John"), ("john atchison", "John Atchison"),
                               ("mary-jane o'neil", "Mary-Jane O'Neil"), ("john's", "John's"),
                               ("McDonald", "McDonald"), ("de la Cruz", "de la Cruz"), ("", ""), ("  maria ", "Maria")):
            self.assertEqual(proper_name(typed), written, typed)

    def test_campaign_texts_use_them(self):
        c = self.contact(first_name="john")
        c.last_name = "ATCHISON"
        self.assertEqual(render_campaign_message("Hi {{ first_name }} {{ last_name }}! {{ full_name }}", c, self.org,
                                                 auto_append_opt_out=False), "Hi John Atchison! John Atchison")


class SeveralTextsTests(AutomationTestCase):
    """One automation, several texts for the same date: e.g. 30 days before, 7 days before and on the day."""

    def three_texts(self, **extra):
        return self.automation("policy_expiration", steps=[(30, "A month to go"), (7, "A week to go"), (0, "Today")],
                               **extra)

    def test_each_text_on_its_day(self):
        self.three_texts(stop_on_reply=False)
        c = self.contact(policy_expiration="2027-02-05")
        for day in (date(2027, 1, 6), date(2027, 1, 29), date(2027, 2, 5)):           # 30 / 7 / 0 days before
            auto.run_automations(datetime.combine(day, time(10, 30), tzinfo=LA))
        self.assertEqual([t.removesuffix(". Reply STOP to opt out.") for t in self.sent_texts(c)],
                         ["A month to go", "A week to go", "Today"])
        self.assertEqual(AutomationSend.objects.filter(contact=c, status=AutomationSend.Status.SENT).count(), 3)

    def test_a_reply_stops_the_later_texts(self):
        self.three_texts()
        c = self.contact(policy_expiration="2027-02-05")
        auto.run_automations(datetime.combine(date(2027, 1, 6), time(10, 30), tzinfo=LA))
        [first] = AutomationSend.objects.filter(contact=c, status=AutomationSend.Status.SENT)
        reply = Message.objects.create(conversation=first.message.conversation, organization=self.org, body="yes",
                                       direction=Message.Direction.INBOUND, sender_type=Message.SenderType.CUSTOMER,
                                       status=Message.Status.RECEIVED)
        Message.objects.filter(pk=reply.pk).update(created_at=first.sent_at + timedelta(hours=1))
        auto.run_automations(datetime.combine(date(2027, 1, 29), time(10, 30), tzinfo=LA))
        week = AutomationSend.objects.get(contact=c, step__days_before=7)
        self.assertEqual((week.status, week.skip_reason),
                         (AutomationSend.Status.SKIPPED, "They replied to an earlier text for this date"))
        self.assertEqual(len(self.sent_texts(c)), 1)

    def test_whats_coming_up_lists_each_text(self):
        a = self.three_texts()
        self.contact(policy_expiration="2027-02-05")
        rows, total = auto.upcoming(a, days=31, now=WEDNESDAY_1030)
        self.assertEqual([(r["step"].days_before, r["send_on"]) for r in rows],
                         [(30, date(2027, 1, 6)), (7, date(2027, 1, 29)), (0, date(2027, 2, 5))])
        self.assertEqual(total, 3)

    def test_the_form_saves_several_texts_and_keeps_their_history(self):
        self.contact(policy_expiration="2027-02-05")
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/automations/new/", {
            "name": "Renewals", "date_field": "policy_expiration", "send_time": "10:00", "stop_on_reply": "on",
            "step_days": ["7", "30", "0"], "step_message": ["Week", "Month", "Today"]})
        self.assertEqual(r.status_code, 302)
        a = Automation.objects.get(name="Renewals")
        self.assertEqual([(st.days_before, st.message_template) for st in a.steps.all()],
                         [(30, "Month"), (7, "Week"), (0, "Today")])                    # in the order they go out
        month = a.steps.get(days_before=30)
        AutomationSend.objects.create(automation=a, step=month, contact=Contact.objects.get(organization=self.org),
                                      occasion=date(2027, 2, 5), send_on=date(2027, 1, 6),
                                      status=AutomationSend.Status.SENT)
        self.client.post(f"/campaigns/automations/{a.id}/", {
            "name": "Renewals", "date_field": "policy_expiration", "send_time": "10:00",
            "step_days": ["30", "0"], "step_message": ["Month, reworded", "Today"]})
        self.assertEqual(a.steps.get(days_before=30).pk, month.pk)                     # same text: already sent stays
        self.assertEqual(AutomationSend.objects.filter(step=month).count(), 1)
        self.assertEqual([st.days_before for st in a.steps.all()], [30, 0])            # the 7-day one is gone

    def test_the_form_checks_the_texts(self):
        self.contact(policy_expiration="2027-02-05")
        self.client.force_login(self.owner)
        base = {"name": "Renewals", "date_field": "policy_expiration", "send_time": "10:00"}
        for steps, error in (([], "Add at least one text."),
                             ([("7", "a"), ("7", "b")], "Two texts go out 7 days before."),
                             ([("30", "a"), ("7", "")], "Text 2: write the message."),
                             ([(str(d), "x") for d in range(6)], "Up to 5 texts per automation.")):
            r = self.client.post("/campaigns/automations/new/", {**base, "step_days": [d for d, _ in steps],
                                                                 "step_message": [m for _, m in steps]})
            self.assertContains(r, error)
        self.assertFalse(Automation.objects.filter(name="Renewals").exists())

    def test_the_form_has_templates_and_a_clear_on_switch(self):
        from campaigns.models import CampaignTemplate
        CampaignTemplate.objects.create(organization=self.org, name="Renewal nudge", category="follow_up",
                                        body="Hi {{ first_name }}, your renewal is coming up!")
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/automations/new/").content.decode()
        self.assertIn('id="sms-templates"', page)
        self.assertIn("Renewal nudge", page)
        self.assertIn("Send these texts automatically", page)
        self.assertIn("Off: it's saved, but nothing is sent.", page)
        self.assertIn("+ Add another text", page)


class RepliesToAutomationTextsTests(AutomationTestCase):
    """A reply to an automation text: Gemma knows what we sent and why, follows the automation's reply instructions,
    and an older campaign's AI settings no longer apply."""

    def setUp(self):
        super().setUp()
        from messaging.ai.fake_client import FakeAIClient
        from messaging.models import AIAssistantConfig
        FakeAIClient.reset()
        self.config = AIAssistantConfig.objects.create(organization=self.org, business_name="Pacific Haven Insurance",
                                                       mode=AIAssistantConfig.Mode.AUTO)

    def send_birthday(self, conversation_campaign=None):
        self.automation(reply_instructions="Thank them warmly. Don't pitch unless they ask.")
        c = self.contact(birthdate="01/06/1990")
        if conversation_campaign is not None:
            from messaging.models import Conversation
            Conversation.objects.create(organization=self.org, contact=c, phone_number=self.number,
                                        last_campaign=conversation_campaign)
        auto.run_automations(WEDNESDAY_1030)
        send = AutomationSend.objects.get(contact=c)
        return c, send, send.message.conversation

    def reply(self, conversation, body):
        return Message.objects.create(conversation=conversation, organization=self.org, body=body,
                                      direction=Message.Direction.INBOUND, sender_type=Message.SenderType.CUSTOMER,
                                      status=Message.Status.RECEIVED)

    def test_the_text_and_gemma_use_the_same_business_name(self):
        c, send, _ = self.send_birthday()
        self.assertIn("from all of us at Pacific Haven Insurance.", send.body)        # not the workspace name
        self.org.ai_config.business_name = ""
        self.org.ai_config.save()
        self.assertIn("Pacific Test", render_campaign_message("{{ business_name }}", c, self.org))   # no AI name

    def test_gemma_is_told_what_we_sent_and_how_to_handle_replies(self):
        from messaging.ai.prompt import build_system_prompt
        _, _, conv = self.send_birthday()
        prompt = build_system_prompt(self.config, conv)
        self.assertIn("AUTOMATED TEXT (our latest text to them was sent automatically", prompt)
        self.assertIn('It was the "Test" text, sent on the date (Birthdate: January 6).', prompt)
        self.assertIn("Happy birthday, Maria!", prompt)
        self.assertIn("follow this first): Thank them warmly. Don't pitch unless they ask.", prompt)
        self.assertIn("NEXT STEP: Reply to what they said, following the AUTOMATED TEXT instructions", prompt)
        self.assertNotIn("ALL REQUIRED QUALIFICATION DATA HAS BEEN COLLECTED", prompt)     # no forced call offer

    def test_a_later_broadcast_or_two_weeks_end_it(self):
        from django.utils import timezone

        from messaging.ai.prompt import _automation_section
        _, send, conv = self.send_birthday()
        self.assertTrue(_automation_section(conv))
        AutomationSend.objects.filter(pk=send.pk).update(sent_at=timezone.now() - timedelta(days=15))
        self.assertEqual(_automation_section(conv), "")
        AutomationSend.objects.filter(pk=send.pk).update(sent_at=timezone.now())
        Message.objects.create(conversation=conv, organization=self.org, body="Big sale!", status=Message.Status.SENT,
                               direction=Message.Direction.OUTBOUND, sender_type=Message.SenderType.CAMPAIGN)
        self.assertEqual(_automation_section(conv), "")

    def test_no_call_offer_is_forced_after_a_birthday_thank_you(self):
        from messaging.ai.fake_client import FakeAIClient
        from messaging.ai.pipeline import process_ai_job
        from messaging.models import AIJob
        _, _, conv = self.send_birthday()
        msg = self.reply(conv, "thank you!")
        # (any other chat: code swaps a reply like this for the next step, a call offer here)
        FakeAIClient.push_response({"reply": "You're welcome! How can I help you today?",
                                    "intent": "answer", "needs_human": False, "handoff_reason": None})
        process_ai_job(AIJob.objects.create(conversation=conv, trigger_message=msg, status=AIJob.Status.PENDING))
        sent = Message.objects.filter(conversation=conv, sender_type=Message.SenderType.AI).values_list("body", flat=True)
        self.assertEqual(list(sent), ["You're welcome! How can I help you today?"])                 # kept as written

    def test_an_older_campaign_with_ai_off_no_longer_applies(self):
        from campaigns.models import Campaign
        from messaging.ai.pipeline import can_run_ai
        old = Campaign.objects.create(organization=self.org, name="Old blast", phone_number=self.number,
                                      message_template="Hi", ai_mode=Campaign.AIMode.OFF)
        _, _, conv = self.send_birthday(conversation_campaign=old)
        conv.refresh_from_db()
        self.assertIsNone(conv.last_campaign)
        self.assertEqual(can_run_ai(self.config, conv, self.reply(conv, "thank you!")), (True, ""))

    def test_the_form_saves_reply_instructions(self):
        self.contact(birthdate="01/06/1990")
        self.client.force_login(self.owner)
        self.client.post("/campaigns/automations/new/", {
            "name": "Birthdays", "date_field": "birthdate", "send_time": "10:00", "step_days": ["0"],
            "step_message": ["Happy birthday!"], "reply_instructions": "Say thanks. No sales talk."})
        a = Automation.objects.get(name="Birthdays")
        self.assertEqual(a.reply_instructions, "Say thanks. No sales talk.")
        self.assertContains(self.client.get("/campaigns/automations/"), "Gemma on replies:")


class StarterTemplatesTests(AutomationTestCase):
    """Every account gets the same 15 starter templates (the pilot agency's 12, word for word, plus Home Quote 1-3), in the same categories:
    new accounts when they're set up, existing ones from migration campaigns/0008."""
    BIRTHDAY = ["Birthday Wishes"]
    RENEWALS = ["Policy Renewal - 1 Week Before", "Policy Renewal - 30 Days Before", "Policy Renewal - Due Now"]

    def names(self, org, category=None):
        from campaigns.models import CampaignTemplate
        qs = CampaignTemplate.objects.filter(organization=org)
        return sorted((qs.filter(category=category) if category else qs).values_list("name", flat=True))

    def test_a_new_account_gets_the_15_in_the_same_categories(self):
        from campaigns.models import TemplateCategory
        from campaigns.services import DEFAULT_CAMPAIGN_TEMPLATES, ensure_default_campaign_templates
        ensure_default_campaign_templates(self.org)
        self.assertEqual(len(self.names(self.org)), 15)
        self.assertEqual(self.names(self.org), sorted(t["name"] for t in DEFAULT_CAMPAIGN_TEMPLATES))
        self.assertEqual(self.names(self.org, "birthday"), self.BIRTHDAY)
        self.assertEqual(self.names(self.org, "renewals"), self.RENEWALS)
        self.assertEqual(len(self.names(self.org, "follow_up")), 6)                    # Auto + Home Quote 1-3
        self.assertEqual(list(TemplateCategory.objects.filter(organization=self.org).order_by("order")
                              .values_list("name", flat=True)),
                         ["Marketing & Broadcasts", "Quick Replies", "Lead Follow-up", "Transactional & Reminders",
                          "Birthday", "Renewals"])

    def test_existing_accounts_get_the_ones_they_miss_once(self):
        import importlib

        from django.apps import apps

        from campaigns.models import CampaignTemplate, TemplateCategory
        migration = importlib.import_module("campaigns.migrations.0008_same_starter_templates_for_every_account")
        CampaignTemplate.objects.create(organization=self.org, name="My promo", category="marketing", body="Hi")
        CampaignTemplate.objects.create(organization=self.org, name="Birthday Wishes", category="marketing",
                                        body="Our own birthday text")                    # theirs: kept as it is
        empty = Organization.objects.create(name="New", slug="new-auto")                  # not set up yet: skipped
        migration.add_missing(apps, None)
        migration.add_missing(apps, None)                                                # running twice adds nothing
        self.assertEqual(len(self.names(self.org)), 13)                                  # 11 added + their 2
        self.assertEqual(self.names(self.org, "renewals"), self.RENEWALS)
        self.assertEqual(CampaignTemplate.objects.get(organization=self.org, name="Birthday Wishes").body,
                         "Our own birthday text")
        self.assertTrue(CampaignTemplate.objects.filter(organization=self.org, name="My promo").exists())
        self.assertEqual(sorted(TemplateCategory.objects.filter(organization=self.org).values_list("slug", flat=True)),
                         ["follow_up", "marketing", "quick_reply", "renewals"])            # only the ones it needed
        self.assertFalse(CampaignTemplate.objects.filter(organization=empty).exists())

    def test_the_birthday_and_renewal_ones_read_right_in_a_text(self):
        from campaigns.services import DEFAULT_CAMPAIGN_TEMPLATES
        bodies = {t["name"]: t["body"] for t in DEFAULT_CAMPAIGN_TEMPLATES if t["category"] in ("birthday", "renewals")}
        self.assertEqual(sorted(bodies), sorted(self.BIRTHDAY + self.RENEWALS))
        c = self.contact()
        text = render_campaign_message(bodies["Birthday Wishes"], c, self.org)
        self.assertTrue(text.startswith("Happy birthday, Maria! Wishing you a wonderful year ahead from all of us at "
                                        "Pacific Test."))
        for body in bodies.values():
            self.assertNotIn("{{", render_campaign_message(body, c, self.org))            # no tag left unfilled


class LeadNamesOnCampaignPagesTests(AutomationTestCase):
    """Lead names typed in lowercase/capitals show properly on the Campaigns pages too (as typed otherwise)."""

    def test_the_filter(self):
        from contacts.templatetags.contact_tags import lead_name
        c = self.contact(first_name="john")
        c.last_name = "ATCHISON"
        self.assertEqual(lead_name(c), "John Atchison")
        c.first_name, c.last_name = "", ""
        self.assertEqual(lead_name(c), c.phone)                                         # no name: the number
        c.first_name, c.last_name = "Mary-Jane", "McDonald"
        self.assertEqual(lead_name(c), "Mary-Jane McDonald")                             # their own capitals kept
        self.assertEqual(lead_name(None), "")

    def test_the_campaign_page_and_automations(self):
        from django.utils import timezone

        from campaigns.models import Campaign
        from campaigns.services import build_campaign_recipients
        soon = timezone.now().astimezone(LA).date() + timedelta(days=5)              # within "Coming up" (30 days)
        c = self.contact(first_name="john", birthdate=soon.strftime("%m/%d/1990"))
        c.last_name = "atchison"
        c.save()
        campaign = Campaign.objects.create(organization=self.org, name="Promo", phone_number=self.number,
                                           message_template="Hi {{ first_name }}", created_by=self.owner)
        build_campaign_recipients(campaign)
        self.client.force_login(self.owner)
        page = self.client.get(f"/campaigns/{campaign.id}/").content.decode()
        self.assertIn("John Atchison", page)
        self.assertNotIn("john atchison", page)
        a = self.automation()
        AutomationSend.objects.create(automation=a, step=a.steps.get(), contact=c, occasion=date(2027, 1, 8),
                                      send_on=date(2027, 1, 8), status=AutomationSend.Status.SENT)
        for url in ("/campaigns/automations/", f"/campaigns/automations/{a.id}/"):
            page = self.client.get(url).content.decode()
            self.assertIn("John Atchison", page, url)
            self.assertNotIn("john atchison", page, url)


class ActivityPageTests(AutomationTestCase):
    """Each automation's Activity page: who got its texts, who's still to get them, who was skipped and why."""

    def setUp(self):
        super().setUp()
        self.a = self.automation(steps=[(7, "Hi {{ first_name }}, a week to go!"), (0, BIRTHDAY_TEXT)])
        self.week, self.day = list(self.a.steps.all())
        def days_from_now(n):                       # never Feb 29: the birth years below aren't leap years
            d = date.today() + timedelta(days=n)
            return d + timedelta(days=1) if (d.month, d.day) == (2, 29) else d
        soon = days_from_now(20)
        self.ana = self.contact(first_name="ana", birthdate=soon.strftime("%m/%d/1980"))      # both texts ahead
        # Ben's and Cy's next birthdays are months away whatever today is (a fixed Jan 15 put Ben's week-before
        # text in "Coming up" from every Dec 10 to Jan 15); their sent / skipped texts below are past ones
        later, much_later = days_from_now(120), days_from_now(200)
        self.ben = self.contact(first_name="ben", birthdate=later.strftime("%m/%d/1970"))
        self.cy = self.contact(first_name="cy", birthdate=much_later.strftime("%m/%d/1975"))
        AutomationSend.objects.create(automation=self.a, step=self.day, contact=self.ben, occasion=date(2026, 1, 15),
                                      send_on=date(2026, 1, 15), status=AutomationSend.Status.SENT,
                                      sent_at=datetime(2026, 1, 15, 10, 0, tzinfo=LA), body="Happy birthday Ben")
        AutomationSend.objects.create(automation=self.a, step=self.week, contact=self.cy, occasion=date(2026, 2, 20),
                                      send_on=date(2026, 2, 13), status=AutomationSend.Status.SKIPPED,
                                      skip_reason="They opted out")

    def page(self, query="", user=None):
        self.client.force_login(user or self.owner)
        return self.client.get(f"/campaigns/automations/{self.a.id}/activity/{query}")

    def test_sent_lists_who_got_which_text(self):
        page = self.page()
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "✓ Sent (1)")
        self.assertContains(page, "Ben")
        self.assertContains(page, "Jan 15, 2026")
        self.assertNotContains(page, "They opted out")

    def test_coming_up_lists_each_text_still_to_go(self):
        page = self.page("?show=upcoming&days=30")
        self.assertContains(page, "Coming up (2)")
        body = page.content.decode()
        self.assertEqual(body.count(">Ana</a>"), 2)                     # the week-before text and the on-the-day text
        self.assertIn("7 days before", body)
        self.assertIn("Scheduled", body)
        self.assertNotIn(">Ben</a>", body)

    def test_coming_up_marks_a_text_waiting_for_its_send_time(self):
        row = auto.upcoming(self.a, days=30)[0][0]
        AutomationSend.objects.create(automation=self.a, step=row["step"], contact=row["contact"],
                                      occasion=row["occasion"], send_on=row["send_on"],
                                      status=AutomationSend.Status.PENDING)
        page = self.page("?show=upcoming&days=30")
        self.assertContains(page, "Waiting for its time")
        self.assertContains(page, "1 waiting today")

    def test_skipped_says_why(self):
        page = self.page("?show=skipped")
        self.assertContains(page, "Skipped &amp; failed (1)")
        self.assertContains(page, "Cy")
        self.assertContains(page, "They opted out")

    def test_bad_query_values_fall_back(self):
        page = self.page("?show=nope&days=abc&page=99")
        self.assertEqual(page.status_code, 200)
        self.assertEqual((page.context["show"], page.context["days"]), ("sent", 90))

    def test_another_workspace_cannot_see_it(self):
        other = Organization.objects.create(name="Other", slug="other-auto", timezone="America/Los_Angeles")
        stranger = User.objects.create_user(email="x@other.test", password="pw-123456789", organization=other,
                                            role=User.Role.OWNER)
        self.assertEqual(self.page(user=stranger).status_code, 404)

    def test_linked_from_the_list_and_the_form(self):
        link = f"/campaigns/automations/{self.a.id}/activity/"
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/campaigns/automations/"), link)
        self.assertContains(self.client.get(f"/campaigns/automations/{self.a.id}/"), link)


class AutomationTestSendTests(AutomationTestCase):
    """🧪 Test from a saved automation: Gemma answers the reply like it would the real text, but the test never
    counts as sent (Activity, stats, the once-a-year rule)."""

    def setUp(self):
        super().setUp()
        from messaging.models import AIAssistantConfig
        self.config = AIAssistantConfig.objects.create(organization=self.org, business_name="Pacific Haven Insurance",
                                                       mode=AIAssistantConfig.Mode.AUTO)

    def send_test(self, automation, contact):
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/test-send/", {
            "message_template": BIRTHDAY_TEXT, "to_phone": contact.phone, "confirm_own": "1",
            "automation_date_field": "birthdate", "days_before": "0", "automation_id": str(automation.id)})
        self.assertEqual(r.status_code, 200, r.content)
        return Message.objects.filter(conversation__contact=contact, sender_type=Message.SenderType.CAMPAIGN).latest("id")

    def test_gemma_gets_the_automation_context_and_the_old_campaign_is_dropped(self):
        from campaigns.models import Campaign
        from messaging.ai.prompt import build_system_prompt
        from messaging.models import Conversation
        a = self.automation(reply_instructions="Thank them warmly. Don't pitch unless they ask.")
        me = self.contact(birthdate="01/06/1990")
        old = Campaign.objects.create(organization=self.org, name="Better rate", phone_number=self.number,
                                      message_template="Want a better rate?")
        Conversation.objects.create(organization=self.org, contact=me, phone_number=self.number, last_campaign=old)
        msg = self.send_test(a, me)
        conv = msg.conversation
        conv.refresh_from_db()
        self.assertIsNone(conv.last_campaign)
        prompt = build_system_prompt(self.config, conv)
        self.assertIn('It was the "Test" text, sent on the date', prompt)
        self.assertIn("follow this first): Thank them warmly.", prompt)
        self.assertIn("for the “Test” automation (on the date). It doesn't count as sent.",
                      conv.messages.filter(sender_type=Message.SenderType.SYSTEM).latest("id").body)

    def test_it_never_counts_as_sent(self):
        a = self.automation()
        me = self.contact(birthdate="01/06/1990")
        self.send_test(a, me)
        self.assertEqual(AutomationSend.all_objects.filter(is_test=True).count(), 1)
        self.assertFalse(a.sends.exists())
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(f"/campaigns/automations/{a.id}/activity/"), "✓ Sent (0)")
        auto.run_automations(WEDNESDAY_1030)                    # the real birthday text still goes out
        self.assertEqual(AutomationSend.objects.get(contact=me).status, AutomationSend.Status.SENT)
        self.assertEqual(len(self.sent_texts(me)), 2)

    def test_unsaved_automation_still_sends_without_a_record(self):
        me = self.contact(birthdate="01/06/1990")
        self.client.force_login(self.owner)
        r = self.client.post("/campaigns/test-send/", {
            "message_template": BIRTHDAY_TEXT, "to_phone": me.phone, "confirm_own": "1",
            "automation_date_field": "birthdate", "days_before": "0", "automation_id": ""})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(AutomationSend.all_objects.exists())

    def test_who_are_you_names_the_business(self):
        from messaging.ai.prompt import build_system_prompt
        conv = self.send_test(self.automation(), self.contact(birthdate="01/06/1990")).conversation
        prompt = build_system_prompt(self.config, conv)
        self.assertIn('say who we are: e.g. "This is the team at Pacific Haven Insurance!"', prompt)
        self.assertIn("never thank or welcome them when they didn't thank us", prompt)


class SimplerNewCampaignPageTests(AutomationTestCase):
    """The New Campaign page has no summary panel or tag buttons, and the AI playbook opens in a popup that's still
    part of the form."""

    def page(self):
        self.client.force_login(self.owner)
        return self.client.get("/campaigns/new/")

    def test_no_summary_or_tag_buttons_and_the_playbook_is_a_popup(self):
        page = self.page()
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'id="campaign-summary"')
        self.assertNotContains(page, "Click tag to insert")
        body = page.content.decode()
        self.assertIn('id="aiPlaybookModal"', body)
        self.assertIn('<span id="ai-mode-label">Default AI Assistant</span>', body)
        form_start = body.index('id="campaign-form"')
        form_end = body.index("</form>", form_start)
        for field in ('name="ai_mode"', 'name="ai_campaign_goal"', 'name="ai_special_instructions"',
                      'name="ai_qualification_questions_json"'):
            self.assertTrue(form_start < body.index(field) < form_end, field)   # the popup's fields still submit

    def test_a_custom_playbook_is_still_saved(self):
        self.contact()
        self.client.force_login(self.owner)
        self.client.post("/campaigns/new/", {
            "name": "Promo", "phone_number_id": self.number.id, "message_template": "Hi {{ first_name }}!",
            "ai_mode": "custom", "ai_campaign_goal": "Book renewal calls", "ai_special_instructions": "Be brief",
            "ai_qualification_questions_json": "[]", "timing": "now", "recontact_leads": "yes", "save_draft": "1"})
        from campaigns.models import Campaign
        c = Campaign.objects.get(name="Promo")
        self.assertEqual((c.ai_mode, c.ai_campaign_goal, c.ai_special_instructions),
                         ("custom", "Book renewal calls", "Be brief"))


class AddLeadsFromCampaignPageTests(AutomationTestCase):
    """Leads can be uploaded (CSV / Excel) or added one by one right on the New Campaign page, with the same popups as
    the Contacts page; they sit outside the campaign form (they have their own form)."""

    def test_campaign_page_has_the_add_leads_popups_outside_its_form(self):
        ContactList.objects.create(organization=self.org, name="Renewals Dec")
        self.client.force_login(self.owner)
        body = self.client.get("/campaigns/new/").content.decode()
        self.assertIn('onclick="openCsvModal()"', body)
        self.assertIn('onclick="openAddContactModal()"', body)
        self.assertIn('id="campaign-lists"', body)
        form_start = body.index('id="campaign-form"')
        form_end = body.index("</form>", form_start)
        for popup in ('id="csvImportModal"', 'id="addContactModal"'):
            self.assertGreater(body.index(popup), form_end, popup)
        self.assertIn(">Renewals Dec</option>", body)                   # lists to add the new leads to
        self.assertIn("window.onLeadsAdded = ", body)

    def test_contacts_page_keeps_them(self):
        self.client.force_login(self.owner)
        page = self.client.get("/contacts/")
        self.assertEqual(page.status_code, 200)
        for bit in ('id="csvImportModal"', 'id="addContactModal"', "Done & View Contacts", "function processCsvImport"):
            self.assertContains(page, bit)
        self.assertNotContains(page, "window.onLeadsAdded = ")            # there it reloads the page as before


class CampaignSuggestionTests(AutomationTestCase):
    """New campaign: the newest 3 leads it goes to say what they asked a quote for (auto / home...), which gives the
    name ("Auto Campaign", then "Auto Campaign 2"...) and the template to start from. Never the list's name."""

    def lead(self, detail, **kw):
        c = self.contact(**kw)
        c.custom_fields = {**c.custom_fields, "detail": json.dumps(detail) if detail is not None else ""}
        c.save()
        return c

    def test_what_a_lead_asked_for(self):
        from campaigns.services import lead_kind
        self.assertEqual(lead_kind(self.lead({"vertical": "Auto"})), "auto")
        self.assertEqual(lead_kind(self.lead({"homePolicy": {"yearBuilt": 1990}, "autoPolicy": {}})), "home")
        self.assertIsNone(lead_kind(self.lead({"autoPolicy": {}, "homePolicy": {}})))
        self.assertIsNone(lead_kind(self.lead(None)))

    def test_name_numbering_and_template(self):
        from campaigns.models import Campaign, CampaignTemplate
        from campaigns.services import suggest_campaign
        intro = CampaignTemplate.objects.create(organization=self.org, name="Auto Quote 1 - Intro", body="Hi",
                                                category="follow_up")
        CampaignTemplate.objects.create(organization=self.org, name="Home & Auto Bundle", body="Hi", category="marketing")
        for _ in range(3):
            self.lead({"vertical": "auto"})
        leads = Contact.objects.filter(organization=self.org)
        s = suggest_campaign(self.org, leads)
        self.assertEqual((s["kind"], s["name"], s["template_id"]), ("auto", "Auto Campaign", intro.id))
        self.assertEqual(s["reason"], "all 3 leads asked for auto quotes, all 1-7 days old")
        Campaign.objects.create(organization=self.org, name="auto campaign", phone_number=self.number,
                                message_template="Hi")
        self.assertEqual(suggest_campaign(self.org, leads)["name"], "Auto Campaign 2")
        Campaign.objects.create(organization=self.org, name="Auto Campaign 2", phone_number=self.number,
                                message_template="Hi")
        self.assertEqual(suggest_campaign(self.org, leads)["name"], "Auto Campaign 3")

    def test_most_of_the_audience_decides_not_the_newest(self):
        from campaigns.services import suggest_campaign
        for _ in range(4):
            self.lead({"vertical": "auto"})
        for _ in range(2):
            self.lead({"vertical": "home"})                              # newest, but fewer
        self.lead(None)                                                  # kind unknown: not counted
        s = suggest_campaign(self.org, Contact.objects.filter(organization=self.org))
        self.assertEqual((s["kind"], s["name"]), ("auto", "Auto Campaign"))
        self.assertEqual(s["reason"], "4 of 6 leads asked for auto quotes, all 1-7 days old")

    def test_a_tie_goes_to_the_newest_and_unknown_gives_nothing(self):
        from campaigns.services import suggest_campaign
        for _ in range(3):
            self.lead({"vertical": "auto"})
        for _ in range(3):
            self.lead({"vertical": "home"})                              # newer: these decide
        s = suggest_campaign(self.org, Contact.objects.filter(organization=self.org))
        self.assertEqual((s["kind"], s["name"], s["template_id"]), ("home", "Home Campaign", None))
        self.assertIsNone(suggest_campaign(self.org, Contact.objects.filter(organization=self.org, first_name="nobody")))

    def test_only_sent_when_the_new_campaign_page_asks(self):
        self.lead({"vertical": "auto"})
        self.client.force_login(self.owner)
        self.assertIsNone(self.client.get("/campaigns/api/audience-preview/").json()["suggestion"])
        self.assertEqual(self.client.get("/campaigns/api/audience-preview/?suggest=1").json()["suggestion"]["name"],
                         "Auto Campaign")
        page = self.client.get("/campaigns/new/").content.decode()
        self.assertIn('params.append("suggest", "1")', page)
        self.assertIn('id="campaign-suggestion"', page)


class QuoteTemplateByLeadAgeTests(AutomationTestCase):
    """The lead's age picks the quote template: Quote 1 (1-7 days), Quote 2 (8-30 days), Quote 3 (over 30 days), for
    auto and home alike. Age comes from the quote request's receivedAt, else a date column, else when it was added."""

    def setUp(self):
        super().setUp()
        from campaigns.services import ensure_default_campaign_templates
        ensure_default_campaign_templates(self.org)
        self.today = timezone.localdate()

    def lead(self, kind="auto", received=None, column=None):
        detail = {"vertical": kind}
        if received is not None:
            detail["receivedAt"] = f"{received.isoformat()}T05:30:40.000Z"
        fields = {"detail": json.dumps(detail)}
        if column is not None:
            fields["lead_created_at"] = column
        return self.contact(**fields)

    def ago(self, days):
        return self.today - timedelta(days=days)

    def test_age_stages(self):
        from campaigns.services import lead_age_stage
        for days, stage in ((0, 1), (1, 1), (7, 1), (8, 2), (30, 2), (31, 3), (90, 3)):
            self.assertEqual(lead_age_stage(self.lead(received=self.ago(days)), self.today)[0], stage, days)

    def test_where_the_date_comes_from(self):
        from campaigns.services import lead_received_on
        self.assertEqual(lead_received_on(self.lead(received=date(2026, 8, 31))), date(2026, 8, 31))
        self.assertEqual(lead_received_on(self.lead(column="08/30/2026 19:28")), date(2026, 8, 30))
        self.assertEqual(lead_received_on(self.lead()), self.today)                # just added, no dates in the file

    def test_template_follows_kind_and_age(self):
        from campaigns.services import suggest_campaign
        cases = (("auto", 3, "Auto Quote 1 - New lead (1-7 days)"), ("auto", 15, "Auto Quote 2 - Follow-up (8-30 days)"),
                 ("auto", 60, "Auto Quote 3 - Older lead (30+ days)"), ("home", 2, "Home Quote 1 - New lead (1-7 days)"),
                 ("home", 20, "Home Quote 2 - Follow-up (8-30 days)"), ("home", 45, "Home Quote 3 - Older lead (30+ days)"))
        for kind, days, template in cases:
            Contact.objects.filter(organization=self.org).delete()
            for _ in range(3):
                self.lead(kind, received=self.ago(days))
            s = suggest_campaign(self.org, Contact.objects.filter(organization=self.org))
            self.assertEqual(s["template_name"], template, (kind, days))
        self.assertEqual(s["reason"], "all 3 leads asked for home quotes, all 30+ days old")

    def test_most_of_the_leads_decide_the_age(self):
        from campaigns.services import suggest_campaign
        for _ in range(4):
            self.lead(received=self.ago(20))
        self.lead(received=self.ago(2))
        s = suggest_campaign(self.org, Contact.objects.filter(organization=self.org))
        self.assertEqual((s["stage"], s["template_name"]), (2, "Auto Quote 2 - Follow-up (8-30 days)"))
        self.assertEqual(s["reason"], "all 5 leads asked for auto quotes, 4 of them 8-30 days old")

    def test_home_templates_are_starters_with_the_auto_wording(self):
        from campaigns.services import DEFAULT_CAMPAIGN_TEMPLATES
        bodies = {t["name"]: t["body"] for t in DEFAULT_CAMPAIGN_TEMPLATES}
        self.assertIn("requesting a home insurance quote!", bodies["Home Quote 1 - New lead (1-7 days)"])
        self.assertIn("Many homeowners find discounts", bodies["Home Quote 3 - Older lead (30+ days)"])
        self.assertEqual(bodies["Auto Quote 2 - Follow-up (8-30 days)"].replace("auto", "home"),
                         bodies["Home Quote 2 - Follow-up (8-30 days)"])


class CampaignAutosaveTests(AutomationTestCase):
    """Going back from the New Campaign page lost everything: the page now keeps it as a draft by itself (autosave)."""

    def autosave(self, url, **fields):
        self.client.force_login(self.owner)
        data = {"name": "", "phone_number_id": self.number.id, "message_template": "", "timing": "immediate", "recontact_leads": "yes",
                "ai_mode": "default", "ai_qualification_questions_json": "[]", "save_draft": "1", "autosave": "1",
                **fields}
        return self.client.post(url, data)

    def test_first_autosave_makes_a_draft_then_updates_it(self):
        from campaigns.models import Campaign
        r = self.autosave("/campaigns/new/", name="Renewals", message_template="Hi {{ first_name }}")
        data = r.json()
        self.assertEqual(data["status"], "saved")
        c = Campaign.objects.get(id=data["id"])
        self.assertEqual((c.name, c.status, c.message_template), ("Renewals", Campaign.Status.DRAFT, "Hi {{ first_name }}"))
        self.assertEqual(data["edit_url"], f"/campaigns/{c.id}/edit/")
        again = self.autosave(data["edit_url"], name="Renewals Dec", message_template="Hi again").json()
        self.assertEqual(again["id"], c.id)
        c.refresh_from_db()
        self.assertEqual((c.name, c.message_template), ("Renewals Dec", "Hi again"))
        self.assertEqual(Campaign.objects.filter(organization=self.org).count(), 1)
        page = self.client.get("/campaigns/")                       # no "Draft saved" banner left over for later
        self.assertNotContains(page, "saved successfully")

    def test_never_stopped_by_a_missing_name_or_number(self):
        from campaigns.models import Campaign
        data = self.autosave("/campaigns/new/", phone_number_id="", message_template="Hi").json()
        c = Campaign.objects.get(id=data["id"])
        self.assertEqual((c.name, c.phone_number_id), ("Untitled draft", self.number.id))

    def test_a_scheduled_campaign_is_never_turned_into_a_draft(self):
        from django.utils import timezone

        from campaigns.models import Campaign
        c = Campaign.objects.create(organization=self.org, name="Later", phone_number=self.number,
                                    message_template="Hi", status=Campaign.Status.SCHEDULED,
                                    scheduled_at=timezone.now() + timedelta(days=1))
        self.assertEqual(self.autosave(f"/campaigns/{c.id}/edit/", name="Changed").json(), {"status": "skipped"})
        c.refresh_from_db()
        self.assertEqual((c.name, c.status), ("Later", Campaign.Status.SCHEDULED))

    def test_the_page_autosaves_new_campaigns_and_drafts_only(self):
        from django.utils import timezone

        from campaigns.models import Campaign
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/campaigns/new/"), "window.campaignAutosave = ")
        draft = Campaign.objects.create(organization=self.org, name="D", phone_number=self.number, message_template="Hi")
        self.assertContains(self.client.get(f"/campaigns/{draft.id}/edit/"), "window.campaignAutosave = ")
        later = Campaign.objects.create(organization=self.org, name="S", phone_number=self.number, message_template="Hi",
                                        status=Campaign.Status.SCHEDULED, scheduled_at=timezone.now() + timedelta(days=1))
        self.assertNotContains(self.client.get(f"/campaigns/{later.id}/edit/"), "window.campaignAutosave = ")


class LeadKindFromFileColumnsTests(AutomationTestCase):
    """Leads uploaded from a vendor file have no quote request: their kind comes from the file's own columns
    ("Vendor Campaign (CID)" = "Auto (Entire State)" / "Home"), else their details (vehicles / year built)."""

    def kind(self, **fields):
        from campaigns.services import lead_kind
        return lead_kind(self.contact(**fields))

    def test_kind_columns(self):
        self.assertEqual(self.kind(vendor_campaign_cid="Auto (Entire State)"), "auto")
        self.assertEqual(self.kind(vendor_campaign_cid="Home", field_1st_vehicle_make="TOYOTA"), "home")   # column wins
        self.assertEqual(self.kind(vertical="Life Insurance"), "life")
        self.assertIsNone(self.kind(vendor_campaign_cid="no_campaign"))
        self.assertIsNone(self.kind(phone_type="Home", address_type="Home"))            # not about the quote
        self.assertIsNone(self.kind(product="Premium"))
        self.assertIsNone(self.kind(vendor_campaign_cid="Automatic renewals"))          # a whole word only

    def test_details(self):
        self.assertEqual(self.kind(field_1st_vehicle_make="HONDA"), "auto")
        self.assertEqual(self.kind(year_built="1975"), "home")
        self.assertIsNone(self.kind(field_3rd_vehicle_year="0"))

    def test_vendor_date_with_seconds_and_am_pm(self):
        from campaigns.services import lead_received_on
        self.assertEqual(lead_received_on(self.contact(lead_created_at="10/08/2026 11:05:46 PM")), date(2026, 10, 8))


class SuggestionsOnDraftsTests(AutomationTestCase):
    """An autosaved draft saved before it had a name ("Untitled draft") still gets the suggested name on its edit
    page; a scheduled campaign's page asks for no suggestion."""

    def test_draft_pages_ask_for_suggestions(self):
        from django.utils import timezone

        from campaigns.models import Campaign
        self.client.force_login(self.owner)
        draft = Campaign.objects.create(organization=self.org, name="Untitled draft", phone_number=self.number,
                                        message_template="")
        page = self.client.get(f"/campaigns/{draft.id}/edit/").content.decode()
        self.assertIn('params.append("suggest", "1")', page)
        self.assertIn('nameInput.value === "Untitled draft"', page)
        self.assertIn('<form id="campaign-form" method="post" autocomplete="off"', page)   # no stale values restored
        later = Campaign.objects.create(organization=self.org, name="S", phone_number=self.number, message_template="Hi",
                                        status=Campaign.Status.SCHEDULED, scheduled_at=timezone.now() + timedelta(days=1))
        self.assertNotIn('params.append("suggest", "1")', self.client.get(f"/campaigns/{later.id}/edit/").content.decode())


class AudienceFirstAndDraftSuggestionTests(AutomationTestCase):
    """The page asks who gets it first (the name and template come from those leads); a draft opened again still
    follows the audience for the name / template it filled in itself, and doesn't count itself when numbering."""

    def test_audience_card_comes_first(self):
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/new/").content.decode()
        self.assertLess(page.index("</span>Audience</h2>"), page.index("</span>Message</h2>"))
        self.assertLess(page.index("</span>Message</h2>"), page.index("</span>Name</h2>"))      # one number: just Name
        self.assertNotIn("recogniseOwnSuggestions", page)                 # a new page has nothing to recognise

    def test_draft_page_recognises_its_own_suggestions_and_sends_its_id(self):
        from campaigns.models import Campaign
        self.client.force_login(self.owner)
        draft = Campaign.objects.create(organization=self.org, name="Home Campaign 2", phone_number=self.number,
                                        message_template="Hi")
        page = self.client.get(f"/campaigns/{draft.id}/edit/").content.decode()
        self.assertIn("recogniseOwnSuggestions", page)
        self.assertIn(f'params.append("campaign", "{draft.id}")', page)

    def test_numbering_leaves_out_the_campaign_being_edited(self):
        from campaigns.models import Campaign
        from campaigns.services import _next_campaign_name
        Campaign.objects.create(organization=self.org, name="Home Campaign", phone_number=self.number, message_template="x")
        mine = Campaign.objects.create(organization=self.org, name="Home Campaign 2", phone_number=self.number,
                                       message_template="x")
        self.assertEqual(_next_campaign_name(self.org, "Home Campaign"), "Home Campaign 3")
        self.assertEqual(_next_campaign_name(self.org, "Home Campaign", exclude_id=mine.id), "Home Campaign 2")


class KeepOwnSuggestedNameTests(AutomationTestCase):
    """Reopening "Auto Campaign 6" while "Auto Campaign 7" exists renamed it "Auto Campaign 8" with the same audience:
    a campaign already named for the kind keeps its name; another kind still renames it."""

    def test_keeps_its_name_while_the_kind_is_the_same(self):
        from campaigns.models import Campaign
        from campaigns.services import _next_campaign_name
        mk = lambda n: Campaign.objects.create(organization=self.org, name=n, phone_number=self.number,  # noqa: E731
                                               message_template="x")
        for n in ("Auto Campaign", "Auto Campaign 7"):
            mk(n)
        mine = mk("Auto Campaign 6")
        self.assertEqual(_next_campaign_name(self.org, "Auto Campaign", exclude_id=mine.id), "Auto Campaign 6")
        self.assertEqual(_next_campaign_name(self.org, "Home Campaign", exclude_id=mine.id), "Home Campaign")
        twin = mk("Auto Campaign 7")                                    # a name another campaign also has: renumbered
        self.assertEqual(_next_campaign_name(self.org, "Auto Campaign", exclude_id=twin.id), "Auto Campaign 8")
        self.assertEqual(_next_campaign_name(self.org, "Auto Campaign"), "Auto Campaign 8")          # a new campaign


class SendFromOnlyWithSeveralNumbersTests(AutomationTestCase):
    """The "Send from" picker shows only when there's more than one number to choose from; with one, the campaign
    simply sends from it."""

    def test_one_number_no_picker(self):
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/new/").content.decode()
        self.assertNotIn('<select id="phone-number-id"', page)
        self.assertIn(f'<input type="hidden" id="phone-number-id" name="phone_number_id" value="{self.number.id}">', page)
        self.assertNotIn("Send from", page)

    def test_two_numbers_picker(self):
        PhoneNumber.objects.create(organization=self.org, e164="+16505550198", is_active=True)
        self.client.force_login(self.owner)
        page = self.client.get("/campaigns/new/").content.decode()
        self.assertIn('<select id="phone-number-id"', page)
        self.assertIn("</span>Name &amp; number</h2>", page)

    def test_saving_with_one_number_uses_it(self):
        from campaigns.models import Campaign
        self.client.force_login(self.owner)
        self.client.post("/campaigns/new/", {"name": "One number", "phone_number_id": str(self.number.id),
                                             "message_template": "Hi", "ai_mode": "default",
                                             "ai_qualification_questions_json": "[]", "timing": "immediate", "recontact_leads": "yes",
                                             "save_draft": "1"})
        self.assertEqual(Campaign.objects.get(name="One number").phone_number, self.number)
