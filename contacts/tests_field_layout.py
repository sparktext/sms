"""The lead page's custom fields: grouped, readable values, empty ones hidden, still editable."""
from datetime import date
from types import SimpleNamespace

from django.test import TestCase

from contacts.field_layout import _birth_text, build_field_layout, display_value, entity_of, topic_of
from contacts.models import Contact, ContactField
from core.models import Organization, User

# Keys a Ricochet360 lead really carries (flat), with this lead's values
RICOCHET = {
    "gender": "Male", "education": "SomeCollege", "birthdate": "1981-03-04", "marital_status": "Married",
    "driver_1_first_name": "Douglas", "driver_1_last_name": "Clinksxales",
    "field_2nd_driver_first_name": "Maria", "field_2nd_driver_s_last_name": "Clinksxales",
    "field_1st_driver_s_dob": "1981-03-04",
    "driver_1_year_of_vehicle": "2019", "driver_1_make_of_vehicle": "Honda", "driver_1_model_of_vehicle": "Civic",
    "field_2nd_vehicle_year": "2016", "field_2nd_vehicle_make": "Ford", "field_2nd_vehicle_vin": "1FTEW1E",
    "driver_4_model_of_vehicle": "", "vehicle_one_collision": "500",
    "dwelling": "", "exterior_wall_type": "Brick", "garage_zip_code": "", "fire_places": "1",
    "current_insurer": "Progressive", "have_insurance": "1", "insured_since": "",
    "life_insurance_amount": "250000",
    "email_subscribe": "1", "enhanced_targeting_silver_intent": "1", "external_crm_lead_id": "0",
    "eqleaduuid": "", "form": "Ricochet360 lead 103354 (Everquote - Live)", "form_begin": "",
    "ftc_start": "08:00:01", "ftc_end": "20:59:59", "ftc_start_helper": "80001",
    "first_call_date": "", "lead_status": "New", "zip_code": "94030", "city": "Millbrae",
    "referral_name": "", "our_price_auto": "1450",
}


def fields(values):
    return [SimpleNamespace(key=k, display_label=k, current_value=v) for k, v in values.items()]


class EntityAndTopicTests(TestCase):
    def test_every_spelling_of_a_numbered_driver_or_vehicle(self):
        self.assertEqual(entity_of("field_1st_driver_s_dob"), ("driver", 1, "dob"))
        self.assertEqual(entity_of("field_2nd_driver_s_last_name"), ("driver", 2, "last_name"))
        self.assertEqual(entity_of("field_2nd_drivers_license"), ("driver", 2, "license"))
        self.assertEqual(entity_of("driver_4_model_of_vehicle"), ("vehicle", 4, "model"))
        self.assertEqual(entity_of("field_3rd_vehicle_vin"), ("vehicle", 3, "vin"))
        self.assertEqual(entity_of("vehicle_one_collision"), ("vehicle", 1, "collision"))
        self.assertIsNone(entity_of("drivers_license"))
        self.assertIsNone(entity_of("current_insurer"))

    def test_topics(self):
        cases = {"ftc_start_helper": "tracking", "eqleaduuid": "tracking", "form_submit": "tracking",
                 "enhanced_targeting_gold_intent": "tracking", "email_subscribe": "tracking",
                 "external_crm_lead_id": "tracking", "garage_zip_code": "home", "zip_code": "address",
                 "life_insurance_amount": "life", "current_insurer": "insurance", "insured_since": "insurance",
                 "education": "applicant", "age_licensed": "applicant", "first_call_date": "activity",
                 "our_price_home": "quote", "referrer_s_phone_number": "referral", "something_new": "other"}
        for key, topic in cases.items():
            self.assertEqual(topic_of(key), topic, key)


class DisplayValueTests(TestCase):
    def test_values_read_like_a_person_would_write_them(self):
        cases = [("email_subscribe", "1", "Yes"), ("enhanced_targeting_silver_intent", "0", "No"),
                 ("fire_places", "1", "1"), ("external_crm_lead_id", "0", ""), ("education", "SomeCollege",
                 "Some college"), ("dwelling", "single_family", "Single family"), ("ftc_end", "20:59:59",
                 "8:59 PM"), ("ftc_end_old", "00:00:00", "12:00 AM"), ("start_date", "1981-03-04", "Mar 4, 1981"),
                 ("our_price_auto", "1450", "$1,450"), ("phone_work", "6505550123", "(650) 555-0123"),
                 ("have_insurance", "true", "Yes"), ("notes", "  ", ""), ("form", "Ricochet360 lead 1", "Ricochet360 lead 1"),
                 ("ftc_start_helper", "80001", "80001"), ("gender", None, "")]
        for key, raw, shown in cases:
            self.assertEqual(display_value(key, raw), shown, key)


class LayoutTests(TestCase):
    def test_ricochet_lead_is_grouped_with_drivers_and_vehicles_as_cards(self):
        layout = build_field_layout(fields(RICOCHET))
        sections = {s["id"]: s for s in layout["sections"]}
        self.assertEqual([s["id"] for s in layout["sections"]][:2], ["applicant", "address"])
        self.assertEqual(layout["sections"][-1]["id"], "tracking")
        self.assertTrue(sections["tracking"]["collapsed"])
        self.assertEqual([c["title"] for c in sections["drivers"]["cards"]],
                         ["Driver 1 · Douglas Clinksxales", "Driver 2 · Maria Clinksxales"])
        self.assertEqual([c["title"] for c in sections["vehicles"]["cards"]],
                         ["Vehicle 1 · 2019 Honda Civic", "Vehicle 2 · 2016 Ford", "Vehicle 4"])
        v1 = sections["vehicles"]["cards"][0]["fields"]
        self.assertEqual([f["label"] for f in v1][:3], ["Year", "Make", "Model"])
        self.assertEqual(layout["filled"] + layout["empty"], len(RICOCHET))
        self.assertEqual(layout["empty"], sum(1 for k, v in RICOCHET.items()
                                              if display_value(k, v) == ""))


class IdentityTests(TestCase):
    def test_applicant_starts_with_who_the_lead_is_and_driver_1_takes_their_name(self):
        lead = SimpleNamespace(first_name="Franklin", last_name="Deegotti", phone="+14155550123",
                               email="", source="Everquote")
        layout = build_field_layout(fields({"marital_status": "Married", "field_1st_driver_s_dob": "1961-07-04"}),
                                    lead)
        sections = {s["id"]: s for s in layout["sections"]}
        applicant = sections["applicant"]["cards"][0]["fields"]
        self.assertEqual([(f["label"], f["display"]) for f in applicant[:4]],
                         [("Name", "Franklin Deegotti"), ("Phone", "(415) 555-0123"), ("Email", ""),
                          ("Source", "Everquote")])
        self.assertTrue(all(f["readonly"] for f in applicant[:4]))
        self.assertEqual(sections["drivers"]["cards"][0]["title"], "Driver 1 · Franklin Deegotti")

    def test_driver_1_with_nothing_filled_shows_the_applicant_and_unused_vehicle_slots_vanish(self):
        lead = SimpleNamespace(first_name="Javier", last_name="Rodriguez", phone="", email="", source="NCC")
        data = {"dob": "12/22/1974", "gender": "Male", "license_status": "Active", "field_1st_driver_s_dob": "",
                "field_2nd_driver_first_name": "Martha", "field_2nd_driver_s_last_name": "Rodriguez",
                "field_1st_vehicle_year": "2009", "field_3rd_vehicle_year": "0", "field_3rd_vehicle_make": "0"}
        layout = build_field_layout(fields(data), lead)
        sections = {s["id"]: s for s in layout["sections"]}
        d1, d2 = sections["drivers"]["cards"]
        self.assertEqual((d1["title"], d2["title"]), ("Driver 1 · Javier Rodriguez", "Driver 2 · Martha Rodriguez"))
        shown = [(f["label"], f["display"]) for f in d1["fields"] if not f["empty"]]
        self.assertEqual(shown, [("Name", "Javier Rodriguez"), ("Date of birth", display_value("dob", "12/22/1974")),
                                 ("Gender", "Male"), ("License status", "Active")])
        v3 = sections["vehicles"]["cards"][1]
        self.assertEqual(v3["title"], "Vehicle 3")
        self.assertTrue(all(f["empty"] for f in v3["fields"]))           # hidden on the page

    def test_birth_dates_show_the_age(self):
        today = date(2026, 12, 8)
        self.assertEqual(_birth_text("12/22/1974", today), "Dec 22, 1974 · age 51")
        self.assertEqual(_birth_text("1961-07-04", today), "Jul 4, 1961 · age 65")
        self.assertEqual(_birth_text("1961-12-08", today), "Dec 8, 1961 · age 65")    # birthday today
        self.assertEqual(_birth_text("13/45/1990", today), "")
        self.assertEqual(display_value("field_2nd_driver_dob", "not a date"), "not a date")

    def test_driver_1_adds_the_applicants_details_to_what_the_vendor_sent(self):
        lead = SimpleNamespace(first_name="Franklin", last_name="Deegotti", phone="", email="", source="x")
        data = {"marital_status": "Married", "education": "SomeCollege", "occupation": "Engineer",
                "dob": "01/01/1970", "field_1st_driver_s_dob": "1961-07-04"}
        layout = build_field_layout(fields(data), lead)
        d1 = next(s for s in layout["sections"] if s["id"] == "drivers")["cards"][0]
        shown = [(f["label"], f["display"], bool(f.get("readonly"))) for f in d1["fields"] if not f["empty"]]
        self.assertEqual(shown, [("Name", "Franklin Deegotti", True),
                                 ("Date of birth", display_value("dob", "1961-07-04"), False),   # the vendor's, not the applicant's
                                 ("Marital status", "Married", True), ("Education", "Some college", True),
                                 ("Occupation", "Engineer", True)])

    def test_relation_to_applicant_moves_to_driver_2(self):
        lead = SimpleNamespace(first_name="Javier", last_name="Rodriguez", phone="", email="", source="x")
        data = {"relation_to_applicant": "Spouse", "field_2nd_driver_first_name": "Martha", "gender": "Male"}
        sections = {s["id"]: s for s in build_field_layout(fields(data), lead)["sections"]}
        d2 = sections["drivers"]["cards"][1]
        self.assertIn(("relation_to_applicant", "Spouse"), [(f["key"], f["display"]) for f in d2["fields"]])
        self.assertNotIn("relation_to_applicant", [f["key"] for f in sections["applicant"]["cards"][0]["fields"]])
        # with no second driver it stays with the applicant
        alone = build_field_layout(fields({"relation_to_applicant": "Self"}), lead)["sections"][0]
        self.assertIn("relation_to_applicant", [f["key"] for f in alone["cards"][0]["fields"]])

    def test_a_home_lead_has_no_driver_1(self):
        # The account has driver/vehicle fields from its auto leads, so a home lead gets them too, all empty
        lead = SimpleNamespace(first_name="Shen", last_name="Zhang", phone="", email="", source="x")
        data = {"lead_type": "Home", "gender": "Male", "credit": "Good", "property_type": "Single Family",
                "driver_1_first_name": "", "driver_1_gender": "", "field_1st_vehicle_year": ""}
        sections = {s["id"]: s for s in build_field_layout(fields(data), lead)["sections"]}
        cards = sections["drivers"]["cards"] if "drivers" in sections else []
        self.assertEqual([f for c in cards for f in c["fields"] if not f["empty"]], [])   # not the applicant
        self.assertNotIn("Driver 1 · Shen Zhang", [c["title"] for c in cards])
        # an auto lead with only a vehicle filled in: the applicant is still Driver 1
        data.update(lead_type="Auto", field_1st_vehicle_year="2019")
        sections = {s["id"]: s for s in build_field_layout(fields(data), lead)["sections"]}
        self.assertEqual(sections["drivers"]["cards"][0]["title"], "Driver 1 · Shen Zhang")

    def test_a_driver_named_in_the_lead_data_keeps_that_name(self):
        lead = SimpleNamespace(first_name="Franklin", last_name="Deegotti", phone="", email="", source="x")
        layout = build_field_layout(fields({"driver_1_first_name": "Frank"}), lead)
        drivers = next(s for s in layout["sections"] if s["id"] == "drivers")
        self.assertEqual(drivers["cards"][0]["title"], "Driver 1 · Frank")


class LeadPageTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pacific", slug="pacific")
        self.user = User.objects.create_user(email="o@p.test", password=None, organization=self.org, role="owner")
        for key in RICOCHET:
            ContactField.objects.create(organization=self.org, key=key, label=key)
        ContactField.objects.create(organization=self.org, key="not_on_this_lead", label="not_on_this_lead")
        self.contact = Contact.objects.create(organization=self.org, phone="+16505550111", first_name="Douglas",
                                              custom_fields=dict(RICOCHET, stage="new"))
        self.client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")

    def test_page_shows_groups_and_readable_values_and_keeps_every_input(self):
        page = self.client.get(f"/contacts/{self.contact.id}/")
        self.assertContains(page, "Lead information")
        self.assertContains(page, "Vehicle 1 · 2019 Honda Civic")
        self.assertContains(page, "Some college")
        self.assertContains(page, "8:59 PM")
        self.assertContains(page, "Tracking &amp; system")
        for key in list(RICOCHET) + ["not_on_this_lead"]:
            self.assertContains(page, f'name="custom_field_{key}"')     # every field still editable
        self.assertContains(page, 'name="custom_field_education" value="SomeCollege"')   # raw value is saved

    def test_saving_unchanged_keeps_raw_values_and_an_edit_lands(self):
        page = self.client.get(f"/contacts/{self.contact.id}/")
        import re
        posted = dict(re.findall(r'name="(custom_field_[^"]+)" value="([^"]*)"', page.content.decode()))
        posted.update({"phone": self.contact.phone, "first_name": "Douglas", "source": "Ricochet",
                       "custom_field_dwelling": "Condo"})
        self.client.post(f"/contacts/{self.contact.id}/edit/", posted)
        self.contact.refresh_from_db()
        cf = self.contact.custom_fields
        self.assertEqual(cf["education"], "SomeCollege")
        self.assertEqual(cf["ftc_end"], "20:59:59")
        self.assertEqual(cf["dwelling"], "Condo")
        self.assertEqual(cf["stage"], "new")                                 # not a form field: kept

    def test_lead_lists_show_as_chips_and_still_save(self):
        from contacts.models import ContactList
        auto, web, other = (ContactList.objects.create(organization=self.org, name=n) for n in ("Auto", "Web", "Other"))
        self.contact.lists.add(auto)
        page = self.client.get(f"/contacts/{self.contact.id}/").content.decode()
        for cl in (auto, web, other):                                      # every list stays in the form...
            self.assertIn(f'name="lists" value="{cl.id}"', page)
        self.assertIn(f'name="lists" value="{auto.id}" checked', page)      # ...only the lead's are checked
        self.assertNotIn(f'name="lists" value="{web.id}" checked', page)
        self.assertIn('id="detailListAdd"', page)
        self.client.post(f"/contacts/{self.contact.id}/edit/", {
            "phone": self.contact.phone, "first_name": "Douglas", "source": "Ricochet",
            "lists_submitted": "1", "lists": [web.id, other.id]})
        self.assertEqual(set(self.contact.lists.values_list("name", flat=True)), {"Web", "Other"})

    def test_notes_are_saved_shown_and_kept_apart_from_vendor_fields(self):
        base = {"phone": self.contact.phone, "first_name": "Douglas", "source": "Ricochet"}
        page = self.client.get(f"/contacts/{self.contact.id}/")
        self.assertContains(page, 'name="notes"')
        self.client.post(f"/contacts/{self.contact.id}/edit/",
                         {**base, "notes": "  Call after 5pm. Wife Maria handles the bills.  "})
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.notes, "Call after 5pm. Wife Maria handles the bills.")
        self.assertNotIn("notes", self.contact.custom_fields)               # not mixed into the lead data
        self.assertContains(self.client.get(f"/contacts/{self.contact.id}/"), "Wife Maria handles the bills.")
        self.client.post(f"/contacts/{self.contact.id}/edit/", base)        # a post without the box keeps them
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.notes, "Call after 5pm. Wife Maria handles the bills.")
        self.client.post(f"/contacts/{self.contact.id}/edit/", {**base, "notes": "x" * 20_000})
        self.contact.refresh_from_db()
        self.assertEqual(len(self.contact.notes), 10_000)


class RicochetClippedKeyTests(TestCase):
    """Production Ricochet leads: "1st_driver_first_name" arrives as "st_driver_first_name" (digits dropped)."""

    def test_clipped_ordinals_and_primary_driver_are_drivers_and_vehicles(self):
        self.assertEqual(entity_of("st_driver_first_name"), ("driver", 1, "first_name"))
        self.assertEqual(entity_of("nd_vehicle_make"), ("vehicle", 2, "make"))
        self.assertEqual(entity_of("rd_vehicle_vin"), ("vehicle", 3, "vin"))
        self.assertEqual(entity_of("primary_driver_sr_22"), ("driver", 1, "sr_22"))
        self.assertIsNone(entity_of("street_address"))
        self.assertIsNone(entity_of("state"))

    def test_a_production_lead_reads_cleanly(self):
        lead = SimpleNamespace(first_name="Maria", last_name="Rodriguez", phone="", email="", source="Ricochet")
        data = {"age": "2 weeks ago", "age_in_days": "19", "education": "HighSchoolDiploma",
                "st_driver_first_name": "Maria", "st_driver_last_name": "Rodriguez",
                "st_driver_birthdate": "1985/08/08", "primary_driver_sr_22": "No",
                "st_vehicle_year": "2023", "st_vehicle_make": "NISSAN", "st_vehicle_estimated_annual_mileage": "12000",
                "level_of_coverage_requested": "State Minimum Coverage", "years_at_current_insurer": "5",
                "property_value": "0", "mortgage_one_interest": "0", "additional_cash": "0",
                "is_test": "No", "pulled": "0", "ricochet_lead_id": "100982", "lead_source": "Everquote"}
        sections = {s["id"]: s for s in build_field_layout(fields(data), lead)["sections"]}
        shown = {sid: {f["label"]: f["display"] for c in s["cards"] for f in c["fields"] if not f["empty"]}
                 for sid, s in sections.items()}
        self.assertNotIn("other", shown)                                  # nothing left over
        self.assertEqual(sections["drivers"]["cards"][0]["title"], "Driver 1 · Maria Rodriguez")
        d1 = shown["drivers"]
        self.assertTrue(d1["Date of birth"].startswith("Aug 8, 1985"))
        self.assertEqual((d1["SR-22"], d1["Education"]), ("No", "High school diploma"))
        self.assertNotIn("Name", d1)                                      # the vendor named Driver 1 already
        self.assertEqual(shown["vehicles"]["Estimated Annual Mileage"], "12,000")
        self.assertEqual(set(shown["insurance"]), {"level_of_coverage_requested", "years_at_current_insurer"})
        self.assertEqual(shown["activity"]["Lead age"], "2 weeks ago")
        self.assertNotIn("Lead age", shown["applicant"])
        self.assertFalse(shown.get("home"))                               # $0 / 0 mortgage values are empty
        self.assertIn("ricochet_lead_id", shown["tracking"])

    def test_the_third_cars_vin_filed_as_primary_phone_result_goes_to_vehicle_3(self):
        lead = SimpleNamespace(first_name="Estella", last_name="Huerta", phone="", email="", source="x")
        data = {"rd_vehicle_ownership": "Owned", "driver_3_make_of_vehicle": "FORD",
                "primary_phone_result": "2FAFP739*WX******", "nd_driver_1st_accident_date": "2025/12/01",
                "nd_driver_first_name": "Luis"}
        sections = {s["id"]: s for s in build_field_layout(fields(data), lead)["sections"]}
        v3 = sections["vehicles"]["cards"][0]
        self.assertEqual(v3["title"], "Vehicle 3 · FORD")
        self.assertIn(("VIN", "2FAFP739*WX******"), [(f["label"], f["display"]) for f in v3["fields"]])
        self.assertNotIn("other", sections)
        d2 = next(c for c in sections["drivers"]["cards"] if c["title"].startswith("Driver 2"))
        self.assertIn("Dec 1, 2025", [f["display"] for f in d2["fields"]])
        # not a VIN, or no third car: left where it was
        alone = build_field_layout(fields({"primary_phone_result": "Answered"}), lead)
        self.assertEqual(alone["sections"][-1]["cards"][0]["fields"][-1]["key"], "primary_phone_result")
