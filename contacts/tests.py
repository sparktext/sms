import json
from unittest.mock import MagicMock, patch

from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError
from django.db import IntegrityError
from django.test import TestCase, override_settings

from contacts.admin import (
    ContactAdmin,
    ContactAdminForm,
)
from contacts.models import Contact, ContactField, ContactList, ImportBatch
from contacts.services import (
    import_contacts_csv,
    ingest_lead_data,
    preview_csv,
    save_contact,
    suggest_column_mappings,
    update_contact,
    validate_csv_mapping,
)
from contacts.utils import normalize_phone
from core.models import Organization


class PhoneNormalizationTests(TestCase):
    def test_phone_normalization_formats(self):
        """Different valid US phone formats normalize to the exact same E.164 string."""
        valid_inputs = [
            "(650) 253-0000",
            "650-253-0000",
            "650 253 0000",
            "650.253.0000",
            "+1 650 253 0000",
            "1-650-253-0000",
            "+16502530000",
        ]
        for phone_in in valid_inputs:
            normalized = normalize_phone(phone_in, default_region="US")
            self.assertEqual(normalized, "+16502530000")

    def test_phone_normalization_invalid_rejected(self):
        """Invalid phone inputs are rejected with a ValidationError."""
        invalid_inputs = [
            "123",
            "abc-def-ghij",
            "555-0100",
            "",
            "   ",
        ]
        for invalid_in in invalid_inputs:
            with self.assertRaises(ValidationError):
                normalize_phone(invalid_in)

    def test_phone_extensions_rejected(self):
        """Phone numbers with extensions (e.g. ext 123, x45) are rejected for SMS."""
        ext_inputs = [
            "(650) 253-0000 ext 123",
            "+16502530000 x45",
            "650-253-0000 ext. 9",
        ]
        for phone_in in ext_inputs:
            with self.assertRaises(ValidationError) as ctx:
                normalize_phone(phone_in)
            self.assertIn("extension", str(ctx.exception).lower())

    @override_settings(DEFAULT_PHONE_REGION="GB")
    def test_phone_region_from_settings(self):
        """Phone region defaults to settings.DEFAULT_PHONE_REGION when not provided."""
        # 020 7946 0991 is a valid UK number
        normalized = normalize_phone("020 7946 0991")
        self.assertEqual(normalized, "+442079460991")


class ContactFieldModelTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Acme Corp", slug="acme")

    def test_contact_field_key_validations(self):
        """Key must start with a lowercase letter, use only lowercase alphanumeric + _, and not be reserved."""
        cf = ContactField.objects.create(organization=self.org, key="valid_key_1", label="Valid Key")
        self.assertEqual(cf.key, "valid_key_1")

        with self.assertRaises(ValidationError):
            ContactField.objects.create(organization=self.org, key="1_digit_start", label="Digit Start")

        with self.assertRaises(ValidationError):
            ContactField.objects.create(organization=self.org, key="bad-key", label="Bad Hyphen")

        with self.assertRaises(ValidationError):
            ContactField.objects.create(organization=self.org, key="phone", label="Phone Custom")

        with self.assertRaises(ValidationError):
            ContactField.objects.create(organization=self.org, key="email", label="Email Custom")

    def test_contact_field_key_and_org_readonly_after_creation(self):
        """Key and Organization cannot be changed after creation."""
        cf = ContactField.objects.create(organization=self.org, key="lead_score", label="Lead Score")
        cf.key = "new_score"
        with self.assertRaises(ValidationError):
            cf.save()

        cf.refresh_from_db()
        org2 = Organization.objects.create(name="Org 2", slug="org2")
        cf.organization = org2
        with self.assertRaises(ValidationError):
            cf.save()


class ContactModelAndServiceTests(TestCase):
    def setUp(self):
        self.org1 = Organization.objects.create(name="Acme Corp", slug="acme")
        self.org2 = Organization.objects.create(name="Beta LLC", slug="beta")

        self.field_topping = ContactField.objects.create(
            organization=self.org1,
            key="favorite_topping",
            label="Favorite Topping",
        )

    def test_duplicate_phone_in_same_org_blocked_at_db_level(self):
        """Duplicate (organization, phone) is rejected by unique constraint."""
        Contact.objects.create(
            organization=self.org1,
            phone="+16502530000",
            first_name="Alice",
        )
        with self.assertRaises(IntegrityError):
            Contact.objects.create(
                organization=self.org1,
                phone="+16502530000",
                first_name="Alice Duplicate",
            )

    def test_same_phone_allowed_in_different_organizations(self):
        """The same phone number can exist across two different organizations."""
        c1 = Contact.objects.create(
            organization=self.org1,
            phone="+16502530000",
            first_name="Alice",
            last_name="Acme",
        )
        c2 = Contact.objects.create(
            organization=self.org2,
            phone="+16502530000",
            first_name="Alice",
            last_name="Beta",
        )
        self.assertNotEqual(c1.pk, c2.pk)
        self.assertEqual(c1.phone, c2.phone)
        self.assertEqual(Contact.objects.filter(phone="+16502530000").count(), 2)

    def test_contact_organization_readonly_after_creation(self):
        """Organization cannot be changed on an existing contact."""
        c = Contact.objects.create(
            organization=self.org1,
            phone="+16502530000",
            first_name="Bob",
        )
        c.organization = self.org2
        with self.assertRaises(ValidationError):
            c.save()

    def test_update_contact_edits_in_place_without_duplicate(self):
        """update_contact modifies the contact in place, normalizes phone, and prevents duplicates."""
        c = Contact.objects.create(
            organization=self.org1,
            phone="+16502530000",
            first_name="Old",
            last_name="Name",
            source=Contact.Source.CSV,
        )

        updated = update_contact(
            contact=c,
            data={
                "phone": "(206) 266-1000",
                "first_name": "New",
                "last_name": "Name",
                "custom_fields": {"favorite_topping": "Pepperoni"},
            },
        )
        self.assertEqual(updated.pk, c.pk)
        self.assertEqual(updated.phone, "+12062661000")
        self.assertEqual(updated.first_name, "New")
        self.assertEqual(updated.last_name, "Name")
        self.assertEqual(updated.source, Contact.Source.CSV)
        self.assertEqual(Contact.objects.filter(organization=self.org1).count(), 1)

    def test_update_contact_detects_phone_collision(self):
        """Changing phone on existing contact to an existing phone in same org raises ValidationError."""
        Contact.objects.create(organization=self.org1, phone="+16502530000", first_name="C1")
        c2 = Contact.objects.create(organization=self.org1, phone="+12062661000", first_name="C2")

        with self.assertRaises(ValidationError):
            update_contact(c2, {"phone": "+16502530000"})

    def test_save_contact_overwrites_only_non_empty_values_and_sets_source_only_on_creation(self):
        """Re-saving/importing does not blank out existing data and preserves source on update."""
        c1, created1 = save_contact(
            self.org1,
            {
                "phone": "+16502530000",
                "first_name": "Alice",
                "last_name": "Smith",
                "email": "alice@example.com",
                "custom_fields": {"favorite_topping": "Cheese"},
            },
            source=Contact.Source.CSV,
        )
        self.assertEqual(c1.source, Contact.Source.CSV)

        c2, created2 = save_contact(
            self.org1,
            {
                "phone": "+16502530000",
                "first_name": "",
                "last_name": "",
                "email": "",
                "custom_fields": {"favorite_topping": "Mushrooms"},
            },
            source=Contact.Source.API,
        )
        self.assertFalse(created2)
        c2.refresh_from_db()
        self.assertEqual(c2.first_name, "Alice")
        self.assertEqual(c2.last_name, "Smith")
        self.assertEqual(c2.email, "alice@example.com")
        self.assertEqual(c2.custom_fields["favorite_topping"], "Mushrooms")
        self.assertEqual(c2.source, Contact.Source.CSV)

    def test_input_validations_email_lengths_value_types(self):
        """Validates email format, string lengths, and custom field value types."""
        with self.assertRaises(ValidationError):
            save_contact(self.org1, {"phone": "+16502530000", "email": "not-an-email"})

        # Timezone is no longer a contact attribute: a stray value is ignored, not stored or validated.
        c, _created = save_contact(self.org1, {"phone": "+16502530000", "timezone": "Mars/Olympus_Mons"})
        self.assertFalse(hasattr(c, "timezone"))

        with self.assertRaises(ValidationError):
            save_contact(self.org1, {
                "phone": "+16502530000",
                "custom_fields": {"favorite_topping": ["mushrooms", "peppers"]},
            })

        c, _created = save_contact(self.org1, {
            "phone": "+16502530000",
            "custom_fields": {"favorite_topping": True},
        })
        self.assertEqual(c.custom_fields["favorite_topping"], True)


class ContactListM2MValidationTests(TestCase):
    def setUp(self):
        self.org1 = Organization.objects.create(name="Org 1", slug="org1")
        self.org2 = Organization.objects.create(name="Org 2", slug="org2")

        self.c1 = Contact.objects.create(organization=self.org1, phone="+16502530000")
        self.c2 = Contact.objects.create(organization=self.org2, phone="+12062661000")

        self.list1 = ContactList.objects.create(organization=self.org1, name="List 1")

    def test_m2m_changed_blocks_cross_organization_contacts(self):
        """ContactList cannot mix contacts from different organizations."""
        self.list1.contacts.add(self.c1)
        self.assertIn(self.c1, self.list1.contacts.all())

        with self.assertRaises(ValidationError):
            self.list1.contacts.add(self.c2)

    def test_contact_list_org_readonly_after_creation(self):
        """Organization cannot be changed on existing ContactList."""
        self.list1.organization = self.org2
        with self.assertRaises(ValidationError):
            self.list1.save()


class CSVImportTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Pizza Shop", slug="pizza")
        self.cf_notes = ContactField.objects.create(
            organization=self.org,
            key="customer_notes",
            label="Customer Notes",
        )
        self.target_list = ContactList.objects.create(organization=self.org, name="VIP List")

    def test_csv_preview_keeps_blank_and_flags_duplicates(self):
        """Preview keeps blank headers and flags duplicate headers."""
        csv_data = "Phone,Name,,Phone,Email\n(650) 253-0000,Alice,X,650-253-0000,a@example.com\n"
        preview = preview_csv(csv_data)
        self.assertIn("", preview["headers"])
        self.assertEqual(preview["duplicate_headers"], ["Phone"])

    def test_csv_decoding_cp1252_fallback_and_warning(self):
        """Fallback to cp1252 when bytes are not valid UTF-8, and warn user."""
        cp1252_bytes = b"Phone,Name\n(650) 253-0000,Ren\x96e\n"
        preview = preview_csv(cp1252_bytes)
        self.assertIsNotNone(preview["warning"])
        self.assertIn("cp1252", preview["warning"])
        # 0x96 in Windows-1252 maps to unicode en-dash '\u2013'
        self.assertEqual(preview["rows"][0][1], "Ren\u2013e")

    def test_validate_csv_mapping_checks(self):
        """Upfront mapping validation enforces single phone column, valid targets, valid add keys, no reserved names."""
        headers = ["Phone", "Name", "BadKey", "ReservedKey"]

        with self.assertRaises(ValidationError) as ctx:
            validate_csv_mapping(self.org, headers, {
                "Name": {"decision": "map", "target": "name"},
            })
        self.assertIn("exactly one 'phone' column", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            validate_csv_mapping(self.org, headers, {
                "Phone": {"decision": "map", "target": "phone"},
                "Name": {"decision": "map", "target": "phone"},
            })
        self.assertIn("cannot map more than one column to 'phone'", str(ctx.exception))

        with self.assertRaises(ValidationError) as ctx:
            validate_csv_mapping(self.org, headers, {
                "Phone": {"decision": "map", "target": "phone"},
                "BadKey": {"decision": "map", "target": "non_existent_field"},
            })
        self.assertIn("is not an approved field", str(ctx.exception))

        # Kept columns ("add") never fail: a reserved, invalid or repeated name is made safe instead
        from contacts.services import resolve_added_keys
        mapping = {
            "Phone": {"decision": "map", "target": "phone"},
            "ReservedKey": {"decision": "add", "target": "email"},
            "BadKey": {"decision": "add", "target": "1_bad_key"},
            "Score": {"decision": "add", "target": "custom_score"},
            "Score again": {"decision": "add", "target": "custom_score"},
        }
        validate_csv_mapping(self.org, headers, mapping)
        self.assertEqual(resolve_added_keys(mapping), {"ReservedKey": "reservedkey", "BadKey": "badkey",
                                                       "Score": "custom_score", "Score again": "score_again"})

    def test_import_batch_attestation_list_and_duplicate_phones(self):
        """Import tracks ImportBatch, handles duplicate in-file phones, attaches contact_list, and records consent attestation."""
        csv_data = (
            "Phone,Name,VipStatus\n"
            "(650) 253-0000,John Doe,Gold\n"
            "(650) 253-0000,John Duplicate,Silver\n"  # in-file duplicate phone
            "(206) 266-1000,Jane Smith,Platinum\n"
        )

        mapping = {
            "Phone": {"decision": "map", "target": "phone"},
            "Name": {"decision": "map", "target": "name"},
            "VipStatus": {"decision": "add", "target": "vip_status"},
        }

        report = import_contacts_csv(
            organization=self.org,
            file_or_content=csv_data,
            column_mapping=mapping,
            contact_list=self.target_list,
            consent_attestation=True,
            attestation_text="Lead sign-up form timestamp 2026-10-30",
            filename="vip_leads.csv",
        )

        self.assertEqual(report["created"], 2)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(len(report["errors"]), 1)
        self.assertIn("Duplicate phone number", report["errors"][0]["error"])

        # Check ImportBatch record
        batch = ImportBatch.objects.get(pk=report["import_batch_id"])
        self.assertEqual(batch.filename, "vip_leads.csv")
        self.assertEqual(batch.created_count, 2)
        self.assertEqual(batch.skipped_count, 1)
        self.assertTrue(batch.consent_attested)
        self.assertEqual(batch.contact_list, self.target_list)

        # Check contact list association
        self.assertEqual(self.target_list.contacts.count(), 2)

        # Check consent was recorded because consent_attestation was True
        from compliance.models import ConsentEvent
        events = ConsentEvent.objects.filter(organization=self.org, source=ConsentEvent.Source.CSV_ATTESTATION)
        self.assertEqual(events.count(), 2)
        for contact in self.target_list.contacts.all():
            self.assertEqual(contact.sms_status, Contact.SMSStatus.OPTED_IN)


class AdminFormValidationTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Acme", slug="acme")
        ContactField.objects.create(organization=self.org, key="tier", label="Tier")

    def test_contact_admin_form_validates_custom_fields_without_500(self):
        """Unknown custom field in admin form clean() raises ValidationError on the form instead of 500 error."""
        form = ContactAdminForm(
            data={
                "organization": self.org.pk,
                "phone": "(650) 253-0000",
                "custom_fields_json": '{"unknown_field": "val"}',
            }
        )
        self.assertFalse(form.is_valid())
        self.assertIn("custom_fields_json", form.errors)
        self.assertIn("Unknown custom field 'unknown_field'", form.errors["custom_fields_json"][0])

    def test_contact_admin_edit_calls_update_contact_no_duplicate(self):
        """Editing an existing contact through ContactAdmin calls update_contact and modifies in-place."""
        c = Contact.objects.create(organization=self.org, phone="+16502530000", first_name="Original", last_name="Lead")

        site = AdminSite()
        admin = ContactAdmin(Contact, site)

        class MockRequest:
            pass

        class MockForm:
            cleaned_data = {
                "phone": "(206) 266-1000",
                "first_name": "Admin",
                "last_name": "Edited",
                "email": "edited@example.com",
                "custom_fields_json": {"tier": "Gold"},
                "external_ids": {},
            }

        admin.save_model(MockRequest(), c, MockForm(), change=True)
        c.refresh_from_db()
        self.assertEqual(c.phone, "+12062661000")
        self.assertEqual(c.first_name, "Admin")
        self.assertEqual(c.last_name, "Edited")
        self.assertEqual(Contact.objects.filter(organization=self.org).count(), 1)


class ContactsViewAndTemplateTests(TestCase):
    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Starlight Cafe", slug="starlight-cafe")
        self.user = User.objects.create_user(
            email="manager@starlight.com",
            password="securepassword123",
            organization=self.org,
            role=User.Role.OWNER,      # contact management is for owners/admins
        )
        self.client.force_login(self.user)

    def test_contacts_list_view_renders_cleanly(self):
        Contact.objects.create(
            organization=self.org,
            phone="+16502530000",
            first_name="John",
            last_name="Doe",
            email="john@example.com",
            sms_status=Contact.SMSStatus.OPTED_IN,
        )
        resp = self.client.get("/contacts/")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "contacts/contacts_list.html")
        self.assertContains(resp, "John")
        self.assertContains(resp, "Doe")
        self.assertContains(resp, "+16502530000")
        self.assertContains(resp, "Opted In")

    def test_contacts_list_filters_by_search_and_status(self):
        Contact.objects.create(organization=self.org, phone="+16502530001", first_name="Alice", last_name="Smith", sms_status=Contact.SMSStatus.OPTED_IN)
        Contact.objects.create(organization=self.org, phone="+16502530002", first_name="Bob", last_name="Jones", sms_status=Contact.SMSStatus.OPTED_OUT)

        # Filter by status
        resp = self.client.get("/contacts/?status=opted_in")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Alice")
        self.assertNotContains(resp, "Bob")

        # Search by query
        resp_q = self.client.get("/contacts/?q=Jones")
        self.assertEqual(resp_q.status_code, 200)
        self.assertContains(resp_q, "Bob")
        self.assertNotContains(resp_q, "Alice")

        # Full-name search + live partial response
        resp_full = self.client.get("/contacts/?q=Alice+Smith")
        self.assertEqual(resp_full.status_code, 200)
        self.assertContains(resp_full, "Alice")
        self.assertNotContains(resp_full, "Bob")
        self.assertContains(resp_full, 'oninput="scheduleContactsSearch()"')
        self.assertContains(resp_full, 'id="contacts-table-container"')

        resp_partial = self.client.get("/contacts/?partial=1&q=Alice+Smith", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_partial.status_code, 200)
        self.assertTemplateUsed(resp_partial, "contacts/partials/contacts_table.html")
        self.assertContains(resp_partial, "Alice")
        self.assertNotContains(resp_partial, "Bob")
        self.assertNotContains(resp_partial, "<header")

    def test_add_contact_ajax_success(self):
        resp = self.client.post(
            "/contacts/new/",
            data={
                "phone": "(650) 253-1111",
                "first_name": "Jane",
                "last_name": "Taylor",
                "email": "jane@example.com",
                "source": "Direct",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        json_data = resp.json()
        self.assertEqual(json_data["status"], "success")
        self.assertEqual(json_data["phone"], "+16502531111")
        self.assertEqual(json_data["first_name"], "Jane")
        self.assertEqual(json_data["last_name"], "Taylor")
        self.assertTrue(Contact.objects.filter(organization=self.org, phone="+16502531111", source="Direct").exists())

        # Test source is compulsory
        fail_resp = self.client.post(
            "/contacts/new/",
            data={
                "phone": "(650) 253-2222",
                "first_name": "No",
                "last_name": "Source",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(fail_resp.status_code, 400)

    def test_import_preview_and_process_flow(self):
        import json

        from django.core.files.uploadedfile import SimpleUploadedFile

        csv_content = b"First Name,Last Name,Phone Number\nCharlie,Brown,650 253 2222\n"
        upload_file = SimpleUploadedFile("test.csv", csv_content, content_type="text/csv")

        # Preview step
        resp_prev = self.client.post(
            "/contacts/import/preview/",
            {"file": upload_file},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_prev.status_code, 200)
        prev_data = resp_prev.json()
        self.assertEqual(prev_data["status"], "success")
        self.assertIn("Phone Number", prev_data["headers"])

        # Process step
        mapping = {
            "First Name": {"decision": "map", "target": "first_name"},
            "Last Name": {"decision": "map", "target": "last_name"},
            "Phone Number": {"decision": "map", "target": "phone"},
        }
        upload_file2 = SimpleUploadedFile("test.csv", csv_content, content_type="text/csv")
        resp_proc = self.client.post(
            "/contacts/import/process/",
            {
                "file": upload_file2,
                "mapping": json.dumps(mapping),
                "consent_attested": "1",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_proc.status_code, 200)
        proc_data = resp_proc.json()
        self.assertEqual(proc_data["status"], "success")
        self.assertEqual(proc_data["report"]["created"], 1)
        c = Contact.objects.get(organization=self.org, phone="+16502532222")
        self.assertEqual(c.first_name, "Charlie")
        self.assertEqual(c.last_name, "Brown")

    def test_import_excel_xlsx_flow(self):
        import io
        import json

        import openpyxl
        from django.core.files.uploadedfile import SimpleUploadedFile

        # Create in-memory XLSX file
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["First Name", "Last Name", "Phone Number", "Email"])
        ws.append(["David", "Miller", "+16502533333", "david@example.com"])
        buf = io.BytesIO()
        wb.save(buf)
        xlsx_bytes = buf.getvalue()

        upload_file = SimpleUploadedFile("contacts.xlsx", xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

        # Preview step
        resp_prev = self.client.post(
            "/contacts/import/preview/",
            {"file": upload_file},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_prev.status_code, 200)
        prev_data = resp_prev.json()
        self.assertEqual(prev_data["status"], "success")
        self.assertIn("Phone Number", prev_data["headers"])

        # Process step
        mapping = {
            "First Name": {"decision": "map", "target": "first_name"},
            "Last Name": {"decision": "map", "target": "last_name"},
            "Phone Number": {"decision": "map", "target": "phone"},
            "Email": {"decision": "map", "target": "email"},
        }
        upload_file2 = SimpleUploadedFile("contacts.xlsx", xlsx_bytes, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        resp_proc = self.client.post(
            "/contacts/import/process/",
            {
                "file": upload_file2,
                "mapping": json.dumps(mapping),
                "consent_attested": "1",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_proc.status_code, 200)
        proc_data = resp_proc.json()
        self.assertEqual(proc_data["status"], "success")
        self.assertEqual(proc_data["report"]["created"], 1)
        c = Contact.objects.get(organization=self.org, phone="+16502533333")
        self.assertEqual(c.first_name, "David")
        self.assertEqual(c.last_name, "Miller")
        self.assertEqual(c.email, "david@example.com")

    def test_sms_status_unknown_displays_no_consent(self):
        c = Contact.objects.create(first_name="Test", last_name="Lead", phone="+16502530000", organization=self.org)
        self.assertEqual(c.sms_status, Contact.SMSStatus.UNKNOWN)
        self.assertEqual(c.get_sms_status_display(), "No consent")

    def test_contact_detail_view_and_edit_flow(self):
        c = Contact.objects.create(
            organization=self.org,
            phone="+16502530000",
            first_name="Antonio",
            last_name="Schjang",
            email="antonio@example.com",
            custom_fields={"tier": "Gold"},
        )
        from compliance.models import ConsentEvent
        from compliance.services import record_consent
        record_consent(
            contact=c,
            event_type=ConsentEvent.EventType.OPT_IN,
            source=ConsentEvent.Source.WEB_FORM,
            proof_text="Signed contract on portal",
        )

        # GET detail view
        resp = self.client.get(f"/contacts/{c.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertTemplateUsed(resp, "contacts/contact_detail.html")
        self.assertContains(resp, "Antonio")
        self.assertContains(resp, "Schjang")
        self.assertContains(resp, "Signed contract on portal")

        # POST edit
        resp_edit = self.client.post(
            f"/contacts/{c.id}/edit/",
            data={
                "phone": "(650) 253-9999",
                "first_name": "Antonio",
                "last_name": "Updated",
                "email": "antonio.new@example.com",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp_edit.status_code, 200)
        c.refresh_from_db()
        self.assertEqual(c.phone, "+16502539999")
        self.assertEqual(c.first_name, "Antonio")
        self.assertEqual(c.last_name, "Updated")

    def test_bulk_assign_to_list(self):
        c1 = Contact.objects.create(organization=self.org, phone="+16502530001", first_name="Lead", last_name="One")
        c2 = Contact.objects.create(organization=self.org, phone="+16502530002", first_name="Lead", last_name="Two")
        cl = ContactList.objects.create(organization=self.org, name="October Leads")

        resp = self.client.post(
            "/contacts/bulk-action/",
            data={
                "action": "add_to_list",
                "list_id": cl.id,
                "contact_ids": [c1.id, c2.id],
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(cl.contacts.count(), 2)

    def test_contact_lists_crud(self):
        # Create
        resp_c = self.client.post("/contacts/lists/new/", {"name": "VIP Club"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_c.status_code, 200)
        cl_id = resp_c.json()["id"]

        # Rename
        resp_e = self.client.post(f"/contacts/lists/{cl_id}/edit/", {"name": "VIP Premium"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_e.status_code, 200)
        self.assertTrue(ContactList.objects.filter(organization=self.org, name="VIP Premium").exists())

        # Index
        resp_idx = self.client.get("/contacts/lists/")
        self.assertEqual(resp_idx.status_code, 200)
        self.assertContains(resp_idx, "VIP Premium")
        self.assertContains(resp_idx, "Active Lists")
        self.assertContains(resp_idx, "Opted In Reach")

        # Delete
        resp_d = self.client.post(f"/contacts/lists/{cl_id}/delete/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_d.status_code, 200)
        self.assertFalse(ContactList.objects.filter(id=cl_id).exists())

    def test_custom_fields_crud(self):
        # Create
        resp_c = self.client.post("/contacts/fields/new/", {"label": "Shoe Size", "key": "shoe_size"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_c.status_code, 200)
        f_id = resp_c.json()["id"]

        # Rename
        resp_e = self.client.post(f"/contacts/fields/{f_id}/edit/", {"label": "Footwear Size"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_e.status_code, 200)
        self.assertTrue(ContactField.objects.filter(organization=self.org, label="Footwear Size").exists())

        # Index
        resp_idx = self.client.get("/contacts/fields/")
        self.assertEqual(resp_idx.status_code, 200)
        self.assertContains(resp_idx, "Footwear Size")

        # Delete
        resp_d = self.client.post(f"/contacts/fields/{f_id}/delete/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp_d.status_code, 200)
        self.assertFalse(ContactField.objects.filter(id=f_id).exists())

    def test_delete_contact_with_conversations_cascades(self):
        from messaging.models import Conversation, PhoneNumber
        phone_obj = PhoneNumber.objects.create(
            organization=self.org,
            e164="+16505550199",
            label="Main Line",
            is_active=True,
        )
        c = Contact.objects.create(
            organization=self.org,
            phone="+16505559876",
            first_name="Delete",
            last_name="Me",
        )
        conv = Conversation.objects.create(
            organization=self.org,
            contact=c,
            phone_number=phone_obj,
        )

        resp = self.client.post(f"/contacts/{c.id}/delete/")
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(Contact.objects.filter(id=c.id).exists())
        self.assertFalse(Conversation.objects.filter(id=conv.id).exists())

    def test_lead_ingest_api_get_schema(self):
        resp = self.client.get(f"/api/v1/leads/?api_key={self.org.api_key}")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["organization"], self.org.name)
        self.assertIn("api_url", data)

    def test_lead_ingest_api_single_lead(self):
        import json
        payload = {
            "phone": "(650) 555-8833",
            "first_name": "Sarah",
            "last_name": "Connor",
            "email": "sarah@cyberdyne.com",
            "list": "Inbound Web Leads",
            "stage": "Intake",
            "form": "Landing Page Beta",
            "city": "Los Angeles",
            "consent": True,
        }
        resp = self.client.post(
            f"/api/v1/leads/?api_key={self.org.api_key}",
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["contact"]["phone"], "+16505558833")

        contact = Contact.objects.get(organization=self.org, phone="+16505558833")
        self.assertEqual(contact.first_name, "Sarah")
        self.assertEqual(contact.last_name, "Connor")
        self.assertEqual(contact.sms_status, Contact.SMSStatus.OPTED_IN)
        self.assertEqual(contact.source, Contact.Source.API)
        self.assertEqual(contact.custom_fields.get("stage"), "Intake")
        self.assertEqual(contact.custom_fields.get("city"), "Los Angeles")

        # List assignment
        target_list = ContactList.objects.get(organization=self.org, name="Inbound Web Leads")
        self.assertTrue(target_list.contacts.filter(id=contact.id).exists())

        # TCPA consent event
        from compliance.models import ConsentEvent
        self.assertTrue(ConsentEvent.objects.filter(contact=contact, source=ConsentEvent.Source.API).exists())

    def test_lead_ingest_api_batch_and_auth_headers(self):
        import json
        batch = [
            {"phone": "+16505557701", "name": "Batch Alice", "email": "alice@test.com"},
            {"phone": "+16505557702", "name": "Batch Bob", "email": "bob@test.com"},
        ]
        # Ingestion via path parameter and Header
        resp = self.client.post(
            f"/api/v1/leads/{self.org.api_key}/",
            data=json.dumps(batch),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.org.api_key}",
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["created_count"], 2)
        self.assertTrue(Contact.objects.filter(organization=self.org, phone="+16505557701").exists())
        self.assertTrue(Contact.objects.filter(organization=self.org, phone="+16505557702").exists())

    def test_lead_ingest_api_invalid_key_and_missing_phone(self):
        import json
        # Invalid key
        resp_401 = self.client.post(
            "/api/v1/leads/?api_key=invalid_key_xyz",
            data=json.dumps({"phone": "+16505551111"}),
            content_type="application/json",
        )
        self.assertEqual(resp_401.status_code, 401)

        # Missing phone
        resp_400 = self.client.post(
            f"/api/v1/leads/?api_key={self.org.api_key}",
            data=json.dumps({"first_name": "No Phone"}),
            content_type="application/json",
        )
        self.assertEqual(resp_400.status_code, 400)

    @patch("requests.get")
    def test_fetch_remote_leads_view(self, mock_get):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "leads": [
                {"phone": "+16505559901", "first_name": "Remote", "last_name": "One"},
                {"phone": "+16505559902", "first_name": "Remote", "last_name": "Two"},
            ]
        }
        mock_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_resp

        target_list = ContactList.objects.create(organization=self.org, name="Remote Leads")
        resp = self.client.post(
            "/contacts/api/fetch-remote/",
            data={
                "url": "https://api.external.com/leads.json",
                "method": "GET",
                "contact_list_id": target_list.id,
                "consent_attested": "1",
            },
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["data"]["created"], 2)
        self.assertEqual(target_list.contacts.count(), 2)

    def test_regenerate_api_key_view(self):
        old_key = self.org.api_key
        resp = self.client.post("/contacts/api/regenerate-key/", HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertNotEqual(data["api_key"], old_key)
        self.org.refresh_from_db()
        self.assertEqual(self.org.api_key, data["api_key"])

    def test_export_contacts_csv(self):
        """Export contacts view streams valid CSV with correct headers and contact data."""
        self.client.force_login(self.user)
        Contact.objects.create(
            organization=self.org,
            phone="+14155552671",
            first_name="ExportTest",
            last_name="User",
            email="export@example.com",
            sms_status=Contact.SMSStatus.OPTED_IN,
            custom_fields={"stage": "Qualified"},
        )
        resp = self.client.get("/contacts/export/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "text/csv")
        self.assertIn("sparktext_contacts_", resp["Content-Disposition"])
        content = resp.content.decode("utf-8")
        self.assertIn("Phone,First Name,Last Name,Email,SMS Status,Stage,Lists,Created At (UTC)", content)
        self.assertIn("+14155552671,ExportTest,User,export@example.com,Opted In,Qualified", content)

    @override_settings(MESSAGING_PROVIDER="fake")
    def test_contact_detail_conversation_history_and_inline_reply(self):
        from messaging.models import Conversation, Message, PhoneNumber

        phone_num = PhoneNumber.objects.create(
            organization=self.org,
            e164="+14155550100",
            label="Main Sales",
            is_active=True,
            is_default=True,
        )
        contact = Contact.objects.create(
            organization=self.org,
            phone="+16505553322",
            first_name="Alex",
            last_name="Taylor",
            sms_status=Contact.SMSStatus.OPTED_IN,
        )
        conv = Conversation.objects.create(
            organization=self.org,
            contact=contact,
            phone_number=phone_num,
            status=Conversation.Status.OPEN,
            unread_count=2,
        )

        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.OUTBOUND,
            sender_type=Message.SenderType.CAMPAIGN,
            body="Fall promo broadcast!",
            status=Message.Status.DELIVERED,
        )
        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.INBOUND,
            sender_type=Message.SenderType.CUSTOMER,
            body="Tell me more about auto rates.",
            status=Message.Status.RECEIVED,
        )
        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.OUTBOUND,
            sender_type=Message.SenderType.AI,
            body="What is your ZIP code?",
            status=Message.Status.DELIVERED,
        )

        # 1. GET contact detail renders the full conversation history & inline reply form
        get_resp = self.client.get(f"/contacts/{contact.id}/")
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "id=\"contact-conversation-card\"")
        self.assertContains(get_resp, "3 messages")
        self.assertContains(get_resp, "Fall promo broadcast!")
        self.assertContains(get_resp, "Tell me more about auto rates.")
        self.assertContains(get_resp, "What is your ZIP code?")
        self.assertContains(get_resp, 'id="contact-reply-form"')

        # 2. POST inline reply via AJAX sends SMS, pauses AI, and clears unread count
        post_resp = self.client.post(
            f"/contacts/{contact.id}/send/",
            data={"conversation_id": conv.id, "body": "Hi Alex, calling you shortly!"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(post_resp.status_code, 200)
        pdata = post_resp.json()
        self.assertEqual(pdata["status"], "success")
        self.assertEqual(pdata["message"]["body"], "Hi Alex, calling you shortly!")
        self.assertTrue(pdata["ai_mode_changed"])

        conv.refresh_from_db()
        self.assertEqual(conv.ai_mode, Conversation.AIMode.OFF)
        self.assertEqual(conv.unread_count, 0)

        # 3. Sending first ever message to a fresh contact with no existing conversation creates one cleanly
        fresh_contact = Contact.objects.create(
            organization=self.org,
            phone="+16505554499",
            first_name="Sam",
            sms_status=Contact.SMSStatus.OPTED_IN,
        )
        first_resp = self.client.post(
            f"/contacts/{fresh_contact.id}/send/",
            data={"body": "Welcome Sam!"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(first_resp.status_code, 200)
        fdata = first_resp.json()
        self.assertEqual(fdata["status"], "success")
        self.assertTrue(Conversation.objects.filter(contact=fresh_contact, organization=self.org).exists())

        # 4. Opted-out contact shows block notice and rejects reply
        opted_out_contact = Contact.objects.create(
            organization=self.org,
            phone="+16505558800",
            first_name="Blocked",
            sms_status=Contact.SMSStatus.OPTED_OUT,
        )
        blocked_get = self.client.get(f"/contacts/{opted_out_contact.id}/")
        self.assertContains(blocked_get, "Sending Currently Blocked")
        self.assertNotContains(blocked_get, 'id="contact-reply-form"')

        blocked_post = self.client.post(
            f"/contacts/{opted_out_contact.id}/send/",
            data={"body": "Trying to send"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(blocked_post.status_code, 400)

    @override_settings(AI_CLIENT="fake", MESSAGING_PROVIDER="fake")
    def test_contact_conversation_summary_and_ai_endpoint(self):
        from messaging.ai.fake_client import FakeAIClient
        from messaging.models import Conversation, Message, PhoneNumber

        FakeAIClient.reset()

        phone_num = PhoneNumber.objects.create(
            organization=self.org,
            e164="+14155550199",
            is_active=True,
        )
        contact = Contact.objects.create(
            organization=self.org,
            phone="+16505557788",
            first_name="Maya",
            sms_status=Contact.SMSStatus.OPTED_IN,
            custom_fields={"stage": "Qualified"},
        )
        conv = Conversation.objects.create(
            organization=self.org,
            contact=contact,
            phone_number=phone_num,
            status=Conversation.Status.NEEDS_HUMAN,
            handoff_reason="Requested custom commercial quote",
            qualification_answers={"coverage_type": "Auto & Home", "zip_code": "94030"},
        )
        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.INBOUND,
            sender_type=Message.SenderType.CUSTOMER,
            body="Looking for auto and home bundle in 94030.",
            status=Message.Status.RECEIVED,
        )
        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.OUTBOUND,
            sender_type=Message.SenderType.AI,
            body="Great, passing this to our licensed rep for your custom bundle quote!",
            status=Message.Status.DELIVERED,
        )

        # 1. GET contact detail renders the Conversation Summary card with metrics & qualification answers
        resp = self.client.get(f"/contacts/{contact.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Lead summary")
        self.assertContains(resp, "Auto &amp; Home")
        self.assertContains(resp, "94030")
        self.assertContains(resp, "Requested custom commercial quote")
        self.assertContains(resp, "generateContactAiSummary()")
        self.assertNotContains(resp, "Latest Exchange")

        # 2. On-demand AI summary endpoint with FakeAIClient response
        FakeAIClient.push_response("- Customer wants Auto & Home bundle.\n- ZIP: 94030.\n- Next: Send personalized bundle quote.")
        sum_resp = self.client.post(
            f"/contacts/{contact.id}/summary/",
            data={"conversation_id": conv.id},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(sum_resp.status_code, 200)
        sdata = sum_resp.json()
        self.assertEqual(sdata["status"], "success")
        self.assertEqual(sdata["source"], "ai")
        self.assertIn("Auto & Home bundle", sdata["summary"])

        # 3. Fallback extractive summary when LLM raises an exception (e.g. offline)
        FakeAIClient.push_response(RuntimeError("Connection refused"))
        fallback_resp = self.client.post(
            f"/contacts/{contact.id}/summary/",
            data={"conversation_id": conv.id},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(fallback_resp.status_code, 200)
        fdata = fallback_resp.json()
        self.assertEqual(fdata["status"], "success")
        self.assertEqual(fdata["source"], "instant")
        self.assertIn("2 total message(s)", fdata["summary"])

    def test_contact_detail_stage_status_and_assignee_controls(self):
        from messaging.models import Conversation, Message, PhoneNumber

        phone_num = PhoneNumber.objects.create(
            organization=self.org,
            e164="+14155550188",
            is_active=True,
        )
        contact = Contact.objects.create(
            organization=self.org,
            phone="+16505558899",
            first_name="Liam",
            sms_status=Contact.SMSStatus.OPTED_IN,
            custom_fields={"stage": "Intake"},
        )
        conv = Conversation.objects.create(
            organization=self.org,
            contact=contact,
            phone_number=phone_num,
            status=Conversation.Status.NEEDS_HUMAN,
        )
        Message.objects.create(
            conversation=conv,
            organization=self.org,
            direction=Message.Direction.INBOUND,
            sender_type=Message.SenderType.CUSTOMER,
            body="Can you send me an updated quote?",
            status=Message.Status.RECEIVED,
        )

        # 1. GET renders interactive stage, conv status, assignee controls, and fixed draft-action URL
        resp = self.client.get(f"/contacts/{contact.id}/")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('id="contact-stage-select"', html)
        self.assertIn('id="contact-conv-status-select"', html)
        self.assertIn('id="contact-assign-select"', html)
        self.assertIn("/draft-action/", html)
        self.assertNotIn("/ai-draft/", html)
        # 60px global header carries rep availability; page header in <main> has icon-only Back arrow before contact title
        header_idx = html.index("<header")
        main_idx = html.index("<main")
        self.assertIn("h-[60px]", html[header_idx:main_idx])
        self.assertIn('id="nav-availability-btn"', html[header_idx:main_idx])
        self.assertNotIn('id="nav-availability-btn"', html[main_idx:])
        self.assertIn('aria-label="Back"', html[main_idx:])
        self.assertIn('data-back', html[main_idx:])            # goes back to the page you came from
        self.assertNotIn("← Back to Contacts", html)
        self.assertLess(
            html.index('aria-label="Back"', main_idx),
            html.index("Liam", main_idx),
        )
        # Name & metadata row sits below the top back arrow + right-side action toolbar
        self.assertLess(
            html.index("Message Lead", main_idx),
            html.index("Liam", main_idx),
        )
        # Consent lives behind the status badge by the name (no separate Consent Status box)
        self.assertNotIn("Consent Status", html[main_idx:])
        self.assertIn('onclick="openAuditHistoryModal()" title="View consent history"', html[main_idx:])
        # Left column: Lead summary on top, then Contact details; the sticky right column is only the conversation
        self.assertLess(html.index("Lead summary", main_idx), html.index("Lead details", main_idx))
        self.assertLess(html.index("Lead details", main_idx), html.index("contact-conversation-card", main_idx))
        self.assertIn("2xl:col-start-2 2xl:row-start-1 2xl:sticky", html[main_idx:])
        right_col = html.index("2xl:col-start-2 2xl:row-start-1 2xl:sticky", main_idx)
        self.assertLess(html.index('id="contact-summary-card"'), right_col)
        self.assertGreater(html.index('id="contact-conversation-card"'), right_col)
        self.assertIn("overflow-x-clip", html[main_idx - 300:main_idx + 300])
        # Non-standard custom stage is preserved in the dropdown
        self.assertRegex(html, r'<option[^>]*value="Intake"[^>]*selected')

        # 2. Update lead stage via AJAX
        stage_resp = self.client.post(
            f"/contacts/{contact.id}/stage/",
            data={"stage": "Quote Sent"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(stage_resp.status_code, 200)
        self.assertEqual(stage_resp.json()["status"], "success")
        self.assertEqual(stage_resp.json()["stage"], "Quote Sent")
        contact.refresh_from_db()
        self.assertEqual(contact.custom_fields.get("stage"), "Quote Sent")
        # ...and the chat shows who changed it (it used to show nothing: the last line was an old call's stage)
        notes = list(Message.objects.filter(conversation=conv, sender_type=Message.SenderType.SYSTEM)
                     .values_list("body", flat=True))
        who = self.user.first_name or self.user.email
        self.assertIn(f"🏷️ Stage changed from Intake to Quote Sent by {who}.", notes)
        self.client.post(f"/contacts/{contact.id}/stage/", data={"stage": "Quote Sent"},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest")         # the same stage again: no second line
        self.assertEqual(Message.objects.filter(conversation=conv, body__startswith="🏷️").count(), 1)

        # 3. Assign rep via AJAX
        assign_resp = self.client.post(
            f"/inbox/{conv.id}/assign/",
            data={"assigned_to_id": str(self.user.id)},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(assign_resp.status_code, 200)
        self.assertEqual(assign_resp.json()["status"], "success")
        conv.refresh_from_db()
        self.assertEqual(conv.assigned_to_id, self.user.id)

        # 4. Update conversation status via AJAX
        status_resp = self.client.post(
            f"/inbox/{conv.id}/status/",
            data={"status": "closed"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(status_resp.status_code, 200)
        self.assertEqual(status_resp.json()["status"], "success")
        self.assertEqual(status_resp.json()["new_status"], "closed")
        conv.refresh_from_db()
        self.assertEqual(conv.status, Conversation.Status.CLOSED)

        # 5. Subsequent GET reflects all persisted updates
        updated_resp = self.client.get(f"/contacts/{contact.id}/")
        self.assertEqual(updated_resp.status_code, 200)
        updated_html = updated_resp.content.decode("utf-8")
        self.assertRegex(updated_html, r'<option[^>]*value="Quote Sent"[^>]*selected')
        self.assertRegex(updated_html, r'<option[^>]*value="closed"[^>]*selected')
        self.assertRegex(updated_html, rf'<option[^>]*value="{self.user.id}"[^>]*selected')

        # 6. Contact with 0 messages still renders the interactive Lead Stage dropdown
        empty_contact = Contact.objects.create(
            organization=self.org,
            phone="+16505559900",
            first_name="Nora",
            sms_status=Contact.SMSStatus.OPTED_IN,
            custom_fields={"stage": "New Lead"},
        )
        empty_resp = self.client.get(f"/contacts/{empty_contact.id}/")
        self.assertEqual(empty_resp.status_code, 200)
        empty_html = empty_resp.content.decode("utf-8")
        self.assertIn('id="contact-stage-select"', empty_html)
        self.assertRegex(empty_html, r'<option[^>]*value="New Lead"[^>]*selected')

    def test_contact_detail_loads_latest_35_with_full_summary_counts(self):
        from datetime import timedelta

        from django.utils import timezone

        from messaging.models import Conversation, Message, PhoneNumber

        phone_num = PhoneNumber.objects.create(
            organization=self.org,
            e164="+14155550177",
            is_active=True,
        )
        contact = Contact.objects.create(
            organization=self.org,
            phone="+16505559977",
            first_name="Chloe",
            sms_status=Contact.SMSStatus.OPTED_IN,
        )
        conv = Conversation.objects.create(
            organization=self.org,
            contact=contact,
            phone_number=phone_num,
        )
        base_dt = timezone.now() - timedelta(days=2)
        created_msgs = []
        for idx in range(1, 46):
            is_sys = idx <= 5
            m = Message.objects.create(
                conversation=conv,
                organization=self.org,
                direction=Message.Direction.OUTBOUND if (idx % 2 == 0 or is_sys) else Message.Direction.INBOUND,
                sender_type=(
                    Message.SenderType.SYSTEM
                    if is_sys
                    else (Message.SenderType.CUSTOMER if idx % 2 else Message.SenderType.AI)
                ),
                body=f"Contact history item #{idx:02d}",
                status=Message.Status.DELIVERED if (idx % 2 == 0 and not is_sys) else Message.Status.RECEIVED,
            )
            Message.objects.filter(pk=m.pk).update(created_at=base_dt + timedelta(minutes=idx))
            created_msgs.append(m)

        resp = self.client.get(f"/contacts/{contact.id}/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.context["chat_messages"]), 35)
        self.assertEqual(resp.context["chat_messages"][0].id, created_msgs[10].id)  # #11
        self.assertEqual(resp.context["chat_messages"][-1].id, created_msgs[-1].id)  # #45
        self.assertTrue(resp.context["has_older_messages"])
        self.assertEqual(resp.context["oldest_msg_id"], created_msgs[10].id)
        self.assertEqual(resp.context["total_msg_count"], 45)
        self.assertEqual(resp.context["conv_summary"]["total"], 40)

        html = resp.content.decode("utf-8")
        self.assertIn("45 messages", html)
        self.assertIn('id="contact-older-messages-banner"', html)
        self.assertIn("Contact history item #45", html)
        self.assertNotIn("Contact history item #01", html)








class InlineListCreationAndNoTimezoneTests(TestCase):
    """Lists can be created from where they are picked; timezone is gone from the contact UI."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Inline Lists Co", slug="inline-lists-co")
        self.other_org = Organization.objects.create(name="Other Co", slug="other-co")
        self.user = User.objects.create_user(
            email="owner@inline.com", password="securepassword123", organization=self.org,
            role=User.Role.OWNER,
        )
        self.client.force_login(self.user)
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    # ---- create_list JSON contract the inline widget relies on
    def test_create_list_ajax_returns_id_and_name(self):
        resp = self.client.post("/contacts/lists/new/", {"name": "Hot Leads"}, **self.ajax)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["status"], "success")
        self.assertEqual(data["name"], "Hot Leads")
        self.assertTrue(ContactList.objects.filter(id=data["id"], organization=self.org).exists())

    def test_create_list_rejects_blank_duplicate_and_too_long(self):
        ContactList.objects.create(organization=self.org, name="Hot Leads")
        for payload in ({"name": "  "}, {"name": "hot leads"}, {"name": "x" * 201}):
            resp = self.client.post("/contacts/lists/new/", payload, **self.ajax)
            self.assertEqual(resp.status_code, 400, payload)
            self.assertEqual(resp.json()["status"], "error")
        self.assertEqual(ContactList.objects.filter(organization=self.org).count(), 1)

    def test_same_list_name_allowed_in_different_orgs(self):
        ContactList.objects.create(organization=self.other_org, name="Hot Leads")
        resp = self.client.post("/contacts/lists/new/", {"name": "Hot Leads"}, **self.ajax)
        self.assertEqual(resp.status_code, 200)

    # ---- a freshly created list can be used straight away
    def test_add_contact_into_just_created_list(self):
        new_id = self.client.post("/contacts/lists/new/", {"name": "Fresh"}, **self.ajax).json()["id"]
        resp = self.client.post("/contacts/new/", {
            "phone": "(650) 253-0000", "first_name": "Ann", "source": "Direct",
            "contact_list_id": str(new_id),
        }, **self.ajax)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(ContactList.objects.get(id=new_id).contacts.count(), 1)

    def test_edit_contact_assigns_just_created_list(self):
        c = Contact.objects.create(organization=self.org, phone="+16502530000", source="Direct")
        new_id = self.client.post("/contacts/lists/new/", {"name": "Fresh"}, **self.ajax).json()["id"]
        resp = self.client.post(f"/contacts/{c.id}/edit/", {
            "phone": "+16502530000", "source": "Direct", "lists_submitted": "1", "lists": [str(new_id)],
        }, **self.ajax)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(list(c.lists.values_list("id", flat=True)), [new_id])

    # ---- the widget is rendered everywhere a list is picked
    def test_list_pages_render_inline_create_widget(self):
        ContactList.objects.create(organization=self.org, name="Existing")
        c = Contact.objects.create(organization=self.org, phone="+16502530000", source="Direct")

        html = self.client.get("/contacts/").content.decode()
        for select_id in ("ac_list_id", "remote_list_id"):
            self.assertIn(f'data-select-id="{select_id}"', html)
        self.assertNotIn('id="csvTargetList"', html)              # a file upload becomes its own list (no picker)
        self.assertIn("lists/new/", html)

        self.assertNotIn("{#", html)  # multi-line {# #} comments leak as visible text
        self.assertNotIn("Inline \"create a contact list\" widget", html)

        html = self.client.get(f"/contacts/{c.id}/").content.decode()
        self.assertNotIn("{#", html)
        self.assertIn('data-chips-id="detailListChips"', html)
        self.assertIn('id="detailListChips"', html)
        self.assertIn("lists/new/", html)

    # ---- timezone is gone from the contact UI and ignored on input
    def test_no_timezone_inputs_on_contact_pages(self):
        c = Contact.objects.create(organization=self.org, phone="+16502530000", source="Direct")
        for url in ("/contacts/", f"/contacts/{c.id}/"):
            html = self.client.get(url).content.decode().lower()
            self.assertNotIn('name="timezone"', html, url)
            self.assertNotIn("america/new_york", html, url)
            self.assertNotIn("ac_timezone", html, url)

    def test_timezone_in_post_or_lead_payload_is_ignored(self):
        resp = self.client.post("/contacts/new/", {
            "phone": "(650) 253-0000", "source": "Direct", "timezone": "Not/AZone",
        }, **self.ajax)
        self.assertEqual(resp.status_code, 200)
        contact, _ = ingest_lead_data(self.org, {"phone": "+16502530001", "timezone": "Mars/Base", "city": "Fresno"})
        self.assertFalse(hasattr(contact, "timezone"))
        self.assertNotIn("timezone", contact.custom_fields)
        self.assertFalse(ContactField.objects.filter(organization=self.org, key="timezone").exists())

    def test_csv_timezone_column_is_skipped_by_mapping_suggestions(self):
        sug = suggest_column_mappings(self.org, ["Phone", "Timezone", "TZ"])
        self.assertEqual(sug["Phone"]["target"], "phone")
        self.assertEqual(sug["Timezone"]["decision"], "skip")
        self.assertEqual(sug["TZ"]["decision"], "skip")


class SpreadsheetUsDateTests(TestCase):
    """Spreadsheet dates are stored as US MM/DD/YYYY; Excel's day/month mix-up is undone."""

    @staticmethod
    def _xlsx(rows):
        import io

        import openpyxl
        wb = openpyxl.Workbook()
        for r in rows:
            wb.active.append(r)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def _column(self, rows):
        from contacts.services import extract_tabular_data
        _headers, data, _warning = extract_tabular_data(self._xlsx(rows), "leads.xlsx")
        return [r[1] for r in data]

    def test_us_file_misread_by_day_month_excel_is_repaired(self):
        import datetime
        col = self._column([["phone", "birthdate"],
                            ["+16502530001", datetime.datetime(1965, 11, 12)],   # Excel read 12/11/1965 as 12 Nov
                            ["+16502530002", "12/25/1965"]])                    # Excel left this as text
        self.assertEqual(col, ["12/11/1965", "12/25/1965"])

    def test_correct_dates_are_kept_and_shown_in_us_format(self):
        import datetime
        col = self._column([["phone", "birthdate"],
                            ["+16502530001", datetime.datetime(1965, 12, 11)],
                            ["+16502530002", datetime.datetime(1965, 12, 25)]])
        self.assertEqual(col, ["12/11/1965", "12/25/1965"])


class EditContactKeepsLeadDataTests(TestCase):
    """Saving the contact form edits only approved fields; lead-form JSON and stage must survive."""

    def test_saving_form_keeps_lead_json_and_stage(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        org = Organization.objects.create(name="Keep Org", slug="keep-org")
        user = get_user_model().objects.create_user(email="keep@example.com", password="pw12345!", organization=org,
                                                    role=get_user_model().Role.OWNER)
        ContactField.objects.create(organization=org, key="city", label="City")
        ContactField.objects.create(organization=org, key="detail", label="detail")   # approved, but hidden on the form
        ContactField.objects.create(organization=org, key="county", label="County")
        contact = Contact.objects.create(organization=org, phone="+16502530111", first_name="Ann", source="Direct",
                                         custom_fields={"city": "Tulare", "detail": '{"person": {"firstName": "Ann"}}',
                                                        "stage": "Qualified", "county": "Tulare"})
        self.client.force_login(user)
        self.client.post(reverse("contacts:edit", args=[contact.id]),
                         {"phone": "+16502530112", "first_name": "Ann", "source": "Direct", "custom_field_city": "Fresno",
                          "custom_field_county": ""})
        contact.refresh_from_db()
        self.assertEqual(contact.custom_fields["city"], "Fresno")
        self.assertEqual(contact.custom_fields["detail"], '{"person": {"firstName": "Ann"}}')
        self.assertEqual(contact.custom_fields["stage"], "Qualified")
        self.assertNotIn("county", contact.custom_fields)          # shown on the form and cleared -> removed
        self.assertEqual(contact.phone, "+16502530112")


class LeadEditorTests(TestCase):
    """Every lead key is shown (even empty ones) and edits are written back in the original's type."""

    PAYLOAD = {
        "person": {"firstName": "Ann", "lastName": "Lee", "occupation": None, "phone": "5594679858",
                   "birthDate": "5/9/1963", "address": {"street": "1 Main St", "city": "Tulare", "county": None}},
        "requestForQuote": None,
        "autoPolicy": {"monthsInsured": 50, "insuranceExpiration": {"year": 2026, "month": 9},
                       "completedTs": {"low": 1788118742, "high": 0, "unsigned": False}, "homeowner": True,
                       "additionalCars": [{"make": "TOYOTA", "year": 2021, "model": "CAMRY", "address": {}}]},
        "vertical": "auto",
    }

    def _names(self, editor):
        return {f["label"]: f for s in editor["sections"]
                for c in s["cards"] + [c for g in s["groups"] for c in g["cards"]] for f in c["fields"]}

    def test_empty_keys_are_shown(self):
        from contacts.lead_editor import build_lead_editor
        fields = self._names(build_lead_editor(self.PAYLOAD))
        for label in ("Request For Quote", "Occupation", "County", "Address", "Vertical", "First Name"):
            self.assertIn(label, fields)
        self.assertTrue(fields["Occupation"]["empty"])
        self.assertEqual(fields["Date of Birth"]["hint"][-3:], "yrs")

    def test_edits_keep_types_and_untouched_values(self):
        import json

        from contacts.lead_editor import apply_lead_edits, build_lead_editor
        cf = {"detail": json.dumps(self.PAYLOAD), "city": "Tulare"}
        fields = self._names(build_lead_editor(self.PAYLOAD))
        posted = [(f["name"], f["value"]) for f in fields.values()]          # everything unchanged
        same, n = apply_lead_edits(cf, posted)
        self.assertEqual(n, 0)
        self.assertIs(same, cf)

        edits = dict(posted)
        edits[fields["Months Continuously Insured"]["name"]] = "60"
        edits[fields["Policy Expiration"]["name"]] = "10/2027"
        edits[fields["Homeowner"]["name"]] = "no"
        edits[fields["Phone"]["name"]] = "(559) 111-2222"
        edits[fields["Occupation"]["name"]] = "Teacher"
        edits[fields["Make"]["name"]] = "HONDA"
        edits[fields["City"]["name"]] = ""
        new_cf, n = apply_lead_edits(cf, edits.items())
        self.assertEqual(n, 7)
        data = json.loads(new_cf["detail"])
        self.assertEqual(data["autoPolicy"]["monthsInsured"], 60)
        self.assertEqual(data["autoPolicy"]["insuranceExpiration"], {"year": 2027, "month": 10})
        self.assertIs(data["autoPolicy"]["homeowner"], False)
        self.assertEqual(data["person"]["phone"], "5591112222")
        self.assertEqual(data["person"]["occupation"], "Teacher")
        self.assertEqual(data["autoPolicy"]["additionalCars"][0]["make"], "HONDA")
        self.assertIsNone(data["person"]["address"]["city"])
        self.assertEqual(data["autoPolicy"]["completedTs"], self.PAYLOAD["autoPolicy"]["completedTs"])
        self.assertEqual(new_cf["city"], "Tulare")

    def test_saving_contact_form_writes_lead_edits(self):
        import json

        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from contacts.lead_editor import build_lead_editor
        org = Organization.objects.create(name="Edit Org", slug="edit-org")
        user = get_user_model().objects.create_user(email="edit@example.com", password="pw12345!", organization=org,
                                                    role=get_user_model().Role.OWNER)
        contact = Contact.objects.create(organization=org, phone="+16502530222", first_name="Ann", source="Direct",
                                         custom_fields={"detail": json.dumps(self.PAYLOAD), "stage": "Qualified"})
        self.client.force_login(user)
        page = self.client.get(reverse("contacts:detail", args=[contact.id]))
        self.assertContains(page, "Lead details")
        self.assertContains(page, 'id="leadSearch"')
        self.assertContains(page, 'name="lead::[&quot;person&quot;,&quot;occupation&quot;]"')
        name = self._names(build_lead_editor(self.PAYLOAD))["Occupation"]["name"]
        self.client.post(reverse("contacts:edit", args=[contact.id]),
                         {"phone": "+16502530222", "first_name": "Ann", "source": "Direct", name: "Nurse"})
        contact.refresh_from_db()
        self.assertEqual(json.loads(contact.custom_fields["detail"])["person"]["occupation"], "Nurse")
        self.assertEqual(contact.custom_fields["stage"], "Qualified")


class ImportColumnSuggestionTests(TestCase):
    """CSV headers that match an existing custom field (key or label) are pre-mapped to it."""

    def test_headers_match_custom_fields_by_key_or_label(self):
        from contacts.services import suggest_column_mappings
        org = Organization.objects.create(name="Map Org", slug="map-org")
        ContactField.objects.create(organization=org, key="zip_code", label="zip_code")
        ContactField.objects.create(organization=org, key="current_insurer", label="Current Insurer")
        ContactField.objects.create(organization=org, key="city", label="city")
        s = suggest_column_mappings(org, ["City", "Zip-Code", "current insurer", "Phone", "notes"])
        self.assertEqual((s["City"]["type"], s["City"]["target"]), ("custom", "city"))
        self.assertEqual(s["Zip-Code"]["target"], "zip_code")
        self.assertEqual(s["current insurer"]["target"], "current_insurer")
        self.assertEqual((s["Phone"]["type"], s["Phone"]["target"]), ("core", "phone"))
        self.assertEqual(s["notes"]["decision"], "add")                  # any other column is kept


class RemoveFromListTests(TestCase):
    """Taking people out of a contact list (they stay in Contacts)."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Lists Org", slug="lists-org")
        self.user = User.objects.create_user(email="owner@lists.test", password="pw-123456789", organization=self.org,
                                             role=User.Role.OWNER)
        self.lst = ContactList.objects.create(organization=self.org, name="Pilot")
        self.other = ContactList.objects.create(organization=self.org, name="Other")
        self.a = Contact.objects.create(organization=self.org, phone="+14155550401", first_name="Ann")
        self.b = Contact.objects.create(organization=self.org, phone="+14155550402", first_name="Ben")
        self.lst.contacts.add(self.a, self.b)
        self.other.contacts.add(self.a)
        self.client.force_login(self.user)

    def test_remove_selected_contacts_from_a_list(self):
        r = self.client.post("/contacts/bulk-action/", {"action": "remove_from_list", "list_id": self.lst.id,
                                                       "contact_ids": [self.a.id]},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.json()["status"], "success")
        self.assertIn("Removed 1 contact(s) from 'Pilot'", r.json()["message"])
        self.assertEqual(list(self.lst.contacts.all()), [self.b])
        self.assertTrue(Contact.objects.filter(id=self.a.id).exists())            # still a contact
        self.assertIn(self.a, self.other.contacts.all())                           # other lists untouched

    def test_only_real_members_are_counted(self):
        outsider = Contact.objects.create(organization=self.org, phone="+14155550403")
        r = self.client.post("/contacts/bulk-action/", {"action": "remove_from_list", "list_id": self.lst.id,
                                                       "contact_ids": [self.a.id, outsider.id]},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertIn("Removed 1 contact(s)", r.json()["message"])

    def test_list_view_offers_remove_from_this_list(self):
        page = self.client.get(f"/contacts/?list={self.lst.id}").content.decode()
        self.assertIn("Remove from “Pilot”", page)
        self.assertIn("Remove from List", page)
        self.assertNotIn("Remove from “", self.client.get("/contacts/").content.decode())

    def test_another_workspaces_list_is_off_limits(self):
        theirs = ContactList.objects.create(organization=Organization.objects.create(name="X", slug="x-lists"), name="T")
        r = self.client.post("/contacts/bulk-action/", {"action": "remove_from_list", "list_id": theirs.id,
                                                       "contact_ids": [self.a.id]},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(r.status_code, 404)


class ListDetailPageTests(TestCase):
    """One page per contact list: see members, add, remove, rename, delete, send a campaign."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="List Page Org", slug="list-page-org")
        self.user = User.objects.create_user(email="owner@listpage.test", password="pw-123456789", organization=self.org,
                                             role=User.Role.OWNER)
        self.lst = ContactList.objects.create(organization=self.org, name="Pilot")
        self.ann = Contact.objects.create(organization=self.org, phone="+14155550501", first_name="Ann",
                                          sms_status=Contact.SMSStatus.OPTED_IN)
        self.bob = Contact.objects.create(organization=self.org, phone="+14155550502", first_name="Bob",
                                          sms_status=Contact.SMSStatus.OPTED_OUT)
        self.cat = Contact.objects.create(organization=self.org, phone="+14155550503", first_name="Cat")
        self.lst.contacts.add(self.ann, self.bob)
        self.client.force_login(self.user)
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def page(self, query=""):
        r = self.client.get(f"/contacts/lists/{self.lst.id}/{query}")
        self.assertEqual(r.status_code, 200)
        return r

    def test_shows_members_counts_and_who_can_be_added(self):
        r = self.page()
        self.assertEqual(r.context["counts"], {"total": 2, "opted_in": 1, "opted_out": 1, "no_consent": 0})
        self.assertEqual([c.first_name for c in r.context["page_obj"]], ["Ann", "Bob"])
        self.assertEqual([c.first_name for c in r.context["candidates"]], ["Cat"])     # not already in it
        html = r.content.decode()
        for text in ("Add Leads", "Rename", "Delete List", "Send Campaign", "Remove"):
            self.assertIn(text, html)

    def test_search_and_consent_filters(self):
        self.assertEqual([c.first_name for c in self.page("?q=ann").context["page_obj"]], ["Ann"])
        self.assertEqual([c.first_name for c in self.page("?status=opted_out").context["page_obj"]], ["Bob"])

    def test_lists_page_opens_it(self):
        html = self.client.get("/contacts/lists/").content.decode()
        self.assertIn(f'href="/contacts/lists/{self.lst.id}/"', html)

    def test_add_existing_and_remove(self):
        r = self.client.post(f"/contacts/lists/{self.lst.id}/add-contacts/", {"contact_ids": [self.cat.id]}, **self.ajax)
        self.assertEqual(r.json()["status"], "success")
        self.assertIn(self.cat, self.lst.contacts.all())
        r = self.client.post("/contacts/bulk-action/", {"action": "remove_from_list", "list_id": self.lst.id,
                                                       "contact_ids": [self.ann.id, self.cat.id]}, **self.ajax)
        self.assertIn("Removed 2 contact(s)", r.json()["message"])
        self.assertEqual(list(self.lst.contacts.all()), [self.bob])
        self.assertEqual(Contact.objects.filter(organization=self.org).count(), 3)     # nobody deleted

    def test_new_contact_consent_tick_box_is_respected(self):
        from compliance.models import ConsentEvent
        url = f"/contacts/lists/{self.lst.id}/add-contacts/"
        self.client.post(url, {"new_phone": "+14155550504", "new_first_name": "Dee", "new_sms_status": "opted_in"}, **self.ajax)
        dee = Contact.objects.get(phone="+14155550504")
        self.assertEqual(dee.sms_status, Contact.SMSStatus.OPTED_IN)
        self.assertTrue(ConsentEvent.objects.filter(contact=dee, event_type=ConsentEvent.EventType.OPT_IN).exists())
        self.client.post(url, {"new_phone": "+14155550505", "new_first_name": "Eve"}, **self.ajax)
        self.assertEqual(Contact.objects.get(phone="+14155550505").sms_status, Contact.SMSStatus.UNKNOWN)
        # someone who opted out is never opted back in by this form
        r = self.client.post(url, {"new_phone": self.bob.phone, "new_sms_status": "opted_in"}, **self.ajax)
        self.bob.refresh_from_db()
        self.assertEqual(self.bob.sms_status, Contact.SMSStatus.OPTED_OUT)
        self.assertIn("stays opted out", r.json()["message"])

    def test_rename_and_delete(self):
        r = self.client.post(f"/contacts/lists/{self.lst.id}/edit/", {"name": "Pilot 2"}, **self.ajax)
        self.assertEqual(r.json()["name"], "Pilot 2")
        r = self.client.post(f"/contacts/lists/{self.lst.id}/delete/")
        self.assertRedirects(r, "/contacts/lists/", fetch_redirect_response=False)
        self.assertFalse(ContactList.objects.filter(id=self.lst.id).exists())
        self.assertEqual(Contact.objects.filter(organization=self.org).count(), 3)

    def test_send_campaign_starts_with_the_list_ticked(self):
        from messaging.models import PhoneNumber
        PhoneNumber.objects.create(organization=self.org, e164="+14155550599", is_active=True)
        html = self.client.get(f"/campaigns/new/?list={self.lst.id}").content.decode()
        self.assertRegex(html, rf'value="{self.lst.id}"\s+checked')

    def test_another_workspaces_list_is_off_limits(self):
        theirs = ContactList.objects.create(organization=Organization.objects.create(name="Y", slug="y-lp"), name="T")
        self.assertEqual(self.client.get(f"/contacts/lists/{theirs.id}/").status_code, 404)
        self.assertEqual(self.client.get(f"/contacts/lists/{theirs.id}/pick-leads/").status_code, 404)

    def test_lists_page_fetches_the_add_leads_popup_only_when_opened(self):
        html = self.client.get("/contacts/lists/").content.decode()
        self.assertIn("Select Existing Leads (3)", html)
        self.assertNotIn(self.cat.phone, html)          # leads are not written into the page (it got over a megabyte)
        leads = self.client.get(f"/contacts/lists/{self.lst.id}/pick-leads/").json()["leads"]
        self.assertEqual([(c["name"], c["member"], c["status"]) for c in leads],
                         [("Ann", True, "opted_in"), ("Bob", True, "opted_out"), ("Cat", False, "unknown")])
        Contact.objects.create(organization=Organization.objects.create(name="Z", slug="z-lp"), phone="+14155550599")
        self.assertEqual(len(self.client.get(f"/contacts/lists/{self.lst.id}/pick-leads/").json()["leads"]), 3)


class ListDetailLiveSearchTests(TestCase):
    """The list page's search-as-you-type and paginator (only the members table is reloaded)."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Live Org", slug="live-org")
        self.user = User.objects.create_user(email="owner@live.test", password="pw-123456789", organization=self.org,
                                             role=User.Role.OWNER)
        self.lst = ContactList.objects.create(organization=self.org, name="Big")
        people = [Contact(organization=self.org, phone=f"+1415556{n:04d}", first_name=f"Person{n:03d}",
                          sms_status=Contact.SMSStatus.OPTED_IN if n % 2 else Contact.SMSStatus.UNKNOWN)
                  for n in range(130)]
        Contact.objects.bulk_create(people)
        self.lst.contacts.add(*Contact.objects.filter(organization=self.org))
        self.client.force_login(self.user)
        self.url = f"/contacts/lists/{self.lst.id}/"

    def test_typing_returns_just_the_table(self):
        r = self.client.get(self.url, {"q": "Person012", "partial": "1"})
        html = r.content.decode()
        self.assertNotIn("<html", html)                                  # only the members piece
        self.assertIn('id="membersResult" data-total="1"', html)
        self.assertIn("Person012", html)
        self.assertNotIn("Person013", html)

    def test_paginator_pages_and_per_page(self):
        r = self.client.get(self.url, {"partial": "1"})
        html = r.content.decode()
        self.assertEqual(len(r.context["page_obj"].object_list), 25)
        self.assertIn("1–25", html)
        self.assertIn("goToPage(2)", html)
        self.assertIn("…", html)                                        # 6 pages: 1 2 … 6
        r = self.client.get(self.url, {"partial": "1", "page": "6"})
        self.assertIn("126–130", r.content.decode())
        r = self.client.get(self.url, {"partial": "1", "per_page": "100"})
        self.assertEqual(len(r.context["page_obj"].object_list), 100)
        r = self.client.get(self.url, {"partial": "1", "per_page": "9999"})   # only 25/50/100 allowed
        self.assertEqual(len(r.context["page_obj"].object_list), 25)

    def test_search_and_consent_filter_together(self):
        r = self.client.get(self.url, {"partial": "1", "q": "Person00", "status": "opted_in"})
        names = [c.first_name for c in r.context["page_obj"]]
        self.assertEqual(names, ["Person001", "Person003", "Person005", "Person007", "Person009"])

    def test_no_match_message(self):
        html = self.client.get(self.url, {"partial": "1", "q": "zzz"}).content.decode()
        self.assertIn("No members match", html)
        self.assertIn("zzz", html)

    def test_search_box_has_no_browser_autofill(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('id="memberSearch"', html)
        self.assertIn('autocomplete="off"', html)


    def test_short_list_has_no_paginator(self):
        self.lst.contacts.set(Contact.objects.filter(organization=self.org)[:3])
        html = self.client.get(self.url, {"partial": "1"}).content.decode()
        self.assertNotIn("Per page", html)
        self.assertNotIn("goToPage(", html)

    def test_stylesheet_link_changes_when_the_css_changes(self):
        html = self.client.get(self.url).content.decode()
        self.assertRegex(html, r'/static/css/app\.css\?v=\d+')


class ListMemberSearchRuleTests(TestCase):
    """Names match from the start ("ar" is not "spark"); phone numbers match any digits."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Search Org", slug="search-org")
        user = User.objects.create_user(email="o@search.test", password="pw-123456789", organization=self.org,
                                        role=User.Role.OWNER)
        self.lst = ContactList.objects.create(organization=self.org, name="L")
        self.lst.contacts.add(
            Contact.objects.create(organization=self.org, phone="+15306841631", first_name="spark"),
            Contact.objects.create(organization=self.org, phone="+14155550111", first_name="Arjun", last_name="Mehta",
                                   email="arjun@example.com"),
            Contact.objects.create(organization=self.org, phone="+14155550112", first_name="Maria", last_name="Arce"),
        )
        self.client.force_login(user)

    def names(self, q):
        r = self.client.get(f"/contacts/lists/{self.lst.id}/", {"q": q, "partial": "1"})
        return sorted(c.first_name for c in r.context["page_obj"])

    def test_names_match_from_the_start(self):
        self.assertEqual(self.names("ar"), ["Arjun", "Maria"])      # Arjun, and Maria Arce; not "spark"
        self.assertEqual(self.names("sp"), ["spark"])
        self.assertEqual(self.names("arjun me"), ["Arjun"])         # full name
        self.assertEqual(self.names("rju"), [])

    def test_phone_digits_and_email(self):
        self.assertEqual(self.names("530 684"), ["spark"])
        self.assertEqual(self.names("+1 (530) 684-1631"), ["spark"])
        self.assertEqual(self.names("555011"), ["Arjun", "Maria"])
        self.assertEqual(self.names("arjun@"), ["Arjun"])


class AssignRepBeforeFirstTextTests(TestCase):
    """Assigned rep on the contact page works for a lead nobody has texted yet (no conversation)."""

    def setUp(self):
        from core.models import User
        from messaging.models import PhoneNumber
        self.org = Organization.objects.create(name="Rep Org", slug="rep-org")
        self.owner = User.objects.create_user(email="owner@rep.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.agent = User.objects.create_user(email="bea@rep.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT, first_name="Bea")
        PhoneNumber.objects.create(organization=self.org, e164="+14155550700", is_active=True)
        self.main = PhoneNumber.objects.create(organization=self.org, e164="+14155550701", is_active=True, is_default=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+14155550702", first_name="Dan")
        self.client.force_login(self.owner)

    def test_the_dropdown_shows_and_picking_a_rep_starts_the_conversation_on_the_main_number(self):
        html = self.client.get(f"/contacts/{self.lead.id}/").content.decode()
        self.assertIn('id="contact-assign-select"', html)
        self.assertIn(f"/contacts/{self.lead.id}/assign/", html)

        r = self.client.post(f"/contacts/{self.lead.id}/assign/", {"assigned_to_id": self.agent.id},
                             HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual((r.status_code, r.json()["status"], r.json()["assigned_to"]), (200, "success", "Bea"))
        [conv] = self.lead.conversations.all()
        self.assertEqual((conv.phone_number, conv.assigned_to, conv.messages.count()), (self.main, self.agent, 0))

        # again (and unassigning) reuses that conversation; the page then shows the rep picked
        self.client.post(f"/contacts/{self.lead.id}/assign/", {"assigned_to_id": ""}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.client.post(f"/contacts/{self.lead.id}/assign/", {"assigned_to_id": self.agent.id},
                         HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertEqual(self.lead.conversations.count(), 1)
        self.assertRegex(self.client.get(f"/contacts/{self.lead.id}/").content.decode(),
                         rf'<option value="{self.agent.id}"\s+selected>')

    def test_no_phone_number_and_other_workspaces(self):
        from core.models import User
        from messaging.models import PhoneNumber
        PhoneNumber.objects.filter(organization=self.org).update(is_active=False)
        r = self.client.post(f"/contacts/{self.lead.id}/assign/", {"assigned_to_id": self.agent.id})
        self.assertEqual(r.status_code, 400)
        self.assertIn("phone number", r.json()["message"])
        self.assertFalse(self.lead.conversations.exists())

        other = Organization.objects.create(name="Other Org", slug="other-org")
        outsider = User.objects.create_user(email="x@other.test", password="pw-123456789", organization=other,
                                            role=User.Role.OWNER)
        self.client.force_login(outsider)
        self.assertEqual(self.client.post(f"/contacts/{self.lead.id}/assign/", {"assigned_to_id": ""}).status_code, 404)

    def test_the_contact_form_has_the_sticky_save_bar(self):
        html = self.client.get(f"/contacts/{self.lead.id}/").content.decode()
        form = html[html.index('id="editContactForm"'):html.index("</form>", html.index('id="editContactForm"'))]
        for part in ('id="contactSaveBar"', 'id="contactUnsaved"', 'id="contactDiscard"', ">\n            Save Changes"):
            self.assertIn(part, form)
        self.assertIn("beforeunload", html)   # leaving with unsaved edits asks first

    def test_laptops_and_phones_get_the_conversation_as_a_slide_in_panel(self):
        html = self.client.get(f"/contacts/{self.lead.id}/").content.decode()
        self.assertIn('id="contact-chat-open"', html)                     # the "Conversation" button (hidden on 2xl)
        drawer = html[html.index('id="contact-chat-drawer"'):html.index('id="contact-conversation-card"')]
        self.assertIn("fixed inset-y-0 right-0", drawer)                  # a panel below 1536px...
        self.assertIn("2xl:sticky", drawer)                               # ...the pinned column on big monitors
        self.assertIn('aria-label="Close conversation"', html)
        self.assertIn("window.toggleContactChat", html)


class KeepEveryColumnTests(TestCase):
    """CSV import keeps every column by default, as its own field, named safely: a real file had a "created_at"
    column, and "Create new custom field" failed with "'created_at' is a reserved field name"."""

    def setUp(self):
        self.org = Organization.objects.create(name="Keep Org", slug="keep-org")

    def test_safe_names(self):
        from contacts.services import safe_field_key
        taken = set()
        self.assertEqual([safe_field_key(h, taken) for h in ("created_at", "eqLeadUUID", "cost", "cost", "2nd phone", "")],
                         ["lead_created_at", "eqleaduuid", "cost", "cost_2", "field_2nd_phone", "field"])

    def test_every_column_is_suggested_to_keep_except_time_zone(self):
        s = suggest_column_mappings(self.org, ["phone", "created_at", "eqLeadUUID", "product", "cost", "Timezone"])
        self.assertEqual(s["phone"]["target"], "phone")
        self.assertEqual({h: s[h]["decision"] for h in ("created_at", "eqLeadUUID", "product", "cost", "Timezone")},
                         {"created_at": "add", "eqLeadUUID": "add", "product": "add", "cost": "add", "Timezone": "skip"})

    def test_a_file_like_the_real_one_imports_everything(self):
        csv_data = ("phone,first_name,created_at,eqLeadUUID,product,cost,email" + chr(10) +
                    "(650) 253-0000,Ana,08/31/2026 06:40,01a0568c-3a71,Preferred,303,ana@example.com" + chr(10))
        headers = ["phone", "first_name", "created_at", "eqLeadUUID", "product", "cost", "email"]
        mapping = {h: {"decision": "add", "label": h} for h in headers}
        mapping["phone"] = {"decision": "map", "target": "phone"}
        mapping["first_name"] = {"decision": "map", "target": "first_name"}
        mapping["email"] = {"decision": "add", "target": "email", "label": "email"}     # kept, not the real email
        report = import_contacts_csv(organization=self.org, file_or_content=csv_data, column_mapping=mapping)
        self.assertEqual((report["created"], report["errors"]), (1, []))
        c = Contact.objects.get(organization=self.org)
        self.assertEqual(c.first_name, "Ana")
        self.assertEqual(c.email or "", "")
        for key, value in (("lead_created_at", "08/31/2026 06:40"), ("eqleaduuid", "01a0568c-3a71"),
                           ("product", "Preferred"), ("cost", "303"), ("lead_email", "ana@example.com")):
            self.assertEqual(c.custom_fields.get(key), value, key)
        self.assertTrue(ContactField.objects.filter(organization=self.org, key="lead_created_at",
                                                    label="created_at").exists())


class PhoneColumnNamesTests(TestCase):
    """Common phone headers are found by themselves, so the import doesn't have to ask."""

    def test_common_phone_headers(self):
        org = Organization.objects.create(name="Phone Hdr Org", slug="phone-hdr-org")
        for header in ("Cell #", "Mobile Number", "Phone 1", "Primary Phone", "Contact Number", "phone_no", "TEL"):
            s = suggest_column_mappings(org, [header])
            self.assertEqual((s[header]["decision"], s[header]["target"]), ("map", "phone"), header)


class ChoosePhoneColumnTests(TestCase):
    """Files with "Phone - Main" / "Phone - Work" (no plain "Phone"): the import picks the phone column itself, from
    the names and the sample rows, instead of asking. A real 125-column vendor file asked."""

    def setUp(self):
        self.org = Organization.objects.create(name="Phone Pick Org", slug="phone-pick-org")

    def pick(self, headers, rows):
        from contacts.services import choose_phone_column
        s = suggest_column_mappings(self.org, headers)
        choose_phone_column(headers, rows, s)
        return [h for h, v in s.items() if v.get("decision") == "map" and v.get("target") == "phone"], s

    def test_vendor_file_main_and_work(self):
        headers = ["Vendor", "Last Status Date", "Is DNC", "First Name", "Email", "Phone - Main", "Phone - Work",
                   "Phone Type"]
        rows = [["Everquote - Live Cal", "10/16/2026 09:51:43", "NO", "Norma", "z@x.com", "19499731630", "", "Mobile"],
                ["Everquote", "10/16/2026", "NO", "Ana", "a@x.com", "(949) 555-0101", "9495550102", "Landline"]]
        picked, s = self.pick(headers, rows)
        self.assertEqual(picked, ["Phone - Main"])
        self.assertEqual(s["Phone - Work"]["decision"], "add")                # kept with the lead
        self.assertNotEqual(s["Phone Type"].get("target"), "phone")

    def test_mobile_first_and_only_columns_with_numbers(self):
        headers = ["Home Phone", "Mobile Phone", "Phone"]
        picked, _ = self.pick(headers, [["6505550101", "6505550102", "n/a"]])
        self.assertEqual(picked, ["Mobile Phone"])
        picked, _ = self.pick(["Phone", "Work Phone"], [["", "+1 650 555 0103"]])     # "Phone" is empty here
        self.assertEqual(picked, ["Work Phone"])

    def test_no_numbers_anywhere_leaves_it_to_ask(self):
        picked, _ = self.pick(["Phone - Main", "Name"], [["", "Ana"]])
        self.assertEqual(picked, [])

    def test_the_upload_preview_picks_it(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from core.models import User
        user = User.objects.create_user(email="o@phonepick.test", password="pw-123456789", organization=self.org,
                                        role=User.Role.OWNER)
        self.client.force_login(user)
        csv_file = SimpleUploadedFile("leads.csv", b"First Name,Phone - Main,Phone - Work\nNorma,19499731630,\n",
                                      content_type="text/csv")
        data = self.client.post("/contacts/import/preview/", {"file": csv_file}).json()
        self.assertEqual(data["suggestions"]["Phone - Main"], {"type": "core", "target": "phone", "decision": "map"})
        self.assertEqual(data["suggestions"]["Phone - Work"]["decision"], "add")


class DncLeadsOptedOutOnImportTests(TestCase):
    """A lead file's "Is DNC" / "Is DNT" / "Do Not Call" column: a YES opts that lead out on import (never texted),
    even with the consent box ticked; everyone else is imported (and opted in) as usual."""

    def setUp(self):
        self.org = Organization.objects.create(name="DNC Org", slug="dnc-org")

    def run_import(self, csv_data, consent=True):
        headers = csv_data.split(chr(10))[0].split(",")
        from contacts.services import choose_phone_column
        rows = [r.split(",") for r in csv_data.split(chr(10))[1:] if r]
        s = suggest_column_mappings(self.org, headers)
        choose_phone_column(headers, rows, s)
        mapping = {h: ({"decision": v["decision"], "target": v.get("target")} if v["decision"] == "map"
                       else {"decision": v["decision"], "label": h}) for h, v in s.items()}
        return import_contacts_csv(organization=self.org, file_or_content=csv_data, column_mapping=mapping,
                                   consent_attestation=consent, filename="vendor.csv")

    def status(self, phone):
        return Contact.objects.get(organization=self.org, phone=phone).sms_status

    def test_dnc_yes_is_opted_out_and_the_rest_opted_in(self):
        report = self.run_import(chr(10).join([
            "First Name,Phone - Main,Is DNC,Is DNT",
            "Ana,6502530001,NO,NO",
            "Ben,6502530002,YES,NO",
            "Cy,6502530003,NO,Yes",
            "Di,6502530004,,",
        ]) + chr(10))
        self.assertEqual((report["created"], report["dnc_opted_out"], report["dnc_columns"]),
                         (4, 2, ["Is DNC", "Is DNT"]))
        self.assertEqual([self.status(f"+165025300{i:02d}") for i in (1, 2, 3, 4)],
                         ["opted_in", "opted_out", "opted_out", "opted_in"])
        from compliance.models import ConsentEvent
        event = ConsentEvent.objects.get(contact__phone="+16502530002")
        self.assertEqual(event.event_type, "opt_out")
        self.assertIn("'Is DNC' = YES", event.proof_text)

    def test_an_opted_in_lead_marked_dnc_later_is_opted_out(self):
        self.run_import("First Name,Phone,Do Not Call" + chr(10) + "Ana,6502530011,N" + chr(10))
        self.assertEqual(self.status("+16502530011"), "opted_in")
        self.run_import("First Name,Phone,Do Not Call" + chr(10) + "Ana,6502530011,Y" + chr(10))
        self.assertEqual(self.status("+16502530011"), "opted_out")

    def test_dnc_column_names(self):
        from contacts.services import dnc_columns
        self.assertEqual(dnc_columns(["Is DNC", "DNT", "Do Not Contact", "do_not_text", "Phone", "Do Not Email",
                                      "Vendor"]), ["Is DNC", "DNT", "Do Not Contact", "do_not_text"])


class StopWinsAndListPerUploadTests(TestCase):
    """Someone who opted out stays opted out when a file is re-imported with the consent box ticked; a lead API
    payload with a DNC flag opts the lead out; each upload becomes its own list ("Auto leads · Dec 1" by what the leads are)."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Stop Org", slug="stop-org")
        self.user = User.objects.create_user(email="o@stop.test", password="pw-123456789", organization=self.org,
                                             role=User.Role.OWNER)

    def import_file(self, content, name="vendor_leads.csv", **extra):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.client.force_login(self.user)
        mapping = {"First Name": {"decision": "map", "target": "first_name"},
                   "Phone": {"decision": "map", "target": "phone"}}
        return self.client.post("/contacts/import/process/", {
            "file": SimpleUploadedFile(name, content.encode(), content_type="text/csv"),
            "mapping": json.dumps(mapping), "consent_attested": "1", **extra}).json()

    def test_stop_wins_on_reimport(self):
        from compliance.models import ConsentEvent
        from compliance.services import record_consent
        self.import_file("First Name,Phone\nAna,6502530021\n")
        ana = Contact.objects.get(organization=self.org, phone="+16502530021")
        record_consent(contact=ana, event_type=ConsentEvent.EventType.OPT_OUT, source=ConsentEvent.Source.KEYWORD,
                       proof_text="Texted STOP")
        self.import_file("First Name,Phone\nAna,6502530021\n")
        ana.refresh_from_db()
        self.assertEqual(ana.sms_status, Contact.SMSStatus.OPTED_OUT)

    def test_each_upload_is_its_own_list(self):
        from zoneinfo import ZoneInfo

        from django.utils import timezone
        data = self.import_file("First Name,Phone\nAna,6502530022\nBen,6502530023\n")
        today = timezone.localdate(timezone=ZoneInfo(self.org.timezone))   # named in the workspace's day
        self.assertEqual(data["list_name"], f"Leads List · {today:%b} {today.day}")
        lst = ContactList.objects.get(id=data["list_id"])
        self.assertEqual(lst.contacts.count(), 2)
        again = self.import_file("First Name,Phone\nCy,6502530024\n")
        self.assertEqual(again["list_name"], f"Leads List · {today:%b} {today.day} (2)")

    def test_a_picked_list_is_still_used_and_a_failed_upload_leaves_no_list(self):
        mine = ContactList.objects.create(organization=self.org, name="Mine")
        data = self.import_file("First Name,Phone\nAna,6502530025\n", contact_list_id=str(mine.id))
        self.assertEqual(data["list_id"], mine.id)
        before = ContactList.objects.filter(organization=self.org).count()
        self.client.post("/contacts/import/process/", {
            "file": __import__("django.core.files.uploadedfile", fromlist=["x"]).SimpleUploadedFile(
                "bad.csv", b"First Name\nAna\n", content_type="text/csv"),
            "mapping": json.dumps({"First Name": {"decision": "map", "target": "first_name"}})})   # no phone column
        self.assertEqual(ContactList.objects.filter(organization=self.org).count(), before)

    def test_api_dnc_flag_opts_out(self):
        from contacts.services import ingest_lead_data
        c1, _ = ingest_lead_data(self.org, {"phone": "6502530026", "first_name": "Ana", "is_dnc": True})
        c2, _ = ingest_lead_data(self.org, {"phone": "6502530027", "person": {"firstName": "Ben", "DNC": "YES"}})
        c3, _ = ingest_lead_data(self.org, {"phone": "6502530028", "first_name": "Cy", "is_dnc": "NO"})
        self.assertEqual([c.sms_status for c in (c1, c2, c3)], ["opted_out", "opted_out", "opted_in"])


class ImportTotalsAddUpTests(TestCase):
    """Total = rows in the file = created + updated + skipped (a row with an error is one skipped row). The result
    screen once showed Total 593 for 589 created + 2 errors."""

    def test_totals(self):
        org = Organization.objects.create(name="Totals Org", slug="totals-org")
        Contact.objects.create(organization=org, phone="+16502530031", source="Direct")
        csv_data = chr(10).join(["Phone", "6502530031", "6502530032", "6502530033", "6502530033", "123"]) + chr(10)
        r = import_contacts_csv(organization=org, file_or_content=csv_data,
                                column_mapping={"Phone": {"decision": "map", "target": "phone"}})
        self.assertEqual((r["total"], r["created"], r["updated"], r["skipped"], len(r["errors"])), (5, 2, 1, 2, 2))
        self.assertEqual(r["total"], r["created"] + r["updated"] + r["skipped"])


class UploadListNamesTests(TestCase):
    """An upload's list is named after what most of its leads are ("Auto leads · Dec 1"), not the vendor's file name
    ("leads report 3619 1796068591 8VwjEBGE")."""

    def test_named_by_kind_and_day(self):
        from django.utils import timezone

        from contacts.services import list_for_upload, name_upload_list
        org = Organization.objects.create(name="Names Org", slug="names-org")
        today = timezone.localdate()
        day = f"{today:%b} {today.day}"

        def upload(kinds):
            lst = list_for_upload(org, "leads report 3619 1796068591 8VwjEBGE.csv")
            for kind in kinds:
                c = Contact.objects.create(organization=org, phone=f"+165025340{Contact.objects.count():02d}",
                                           source="Direct", custom_fields={"vendor_campaign_cid": kind})
                lst.contacts.add(c)
            return name_upload_list(lst).name

        self.assertEqual(upload(["Auto (Entire State)", "Auto", "Home"]), f"Auto Leads List · {day}")
        self.assertEqual(upload(["Auto"]), f"Auto Leads List · {day} (2)")
        self.assertEqual(upload(["Home", "Home"]), f"Home Leads List · {day}")
        self.assertEqual(upload(["no_campaign"]), f"Leads List · {day}")


class LeadStagesTests(TestCase):
    """The stage list: call results added, Sold instead of Closed Won, no Closed Lost, Quoted - Not Interested after
    Quote Sent; every picker shows it and the AI never overwrites what an agent set."""

    def test_the_list(self):
        from contacts.stages import AGENT_STAGES, STAGE_VALUES
        self.assertEqual(STAGE_VALUES, ["New Lead", "Called", "No Answer", "Voicemail", "Talked", "Qualified",
                                        "Not Qualified", "Quote Sent", "Quoted - Not Interested", "Sold"])
        self.assertTrue({"Sold", "Quoted - Not Interested", "Quote Sent"} <= AGENT_STAGES)
        from messaging.ai.pipeline import AGENT_PROTECTED_STAGES
        self.assertIs(AGENT_PROTECTED_STAGES, AGENT_STAGES)

    def test_pickers_show_it(self):
        from core.models import User
        from messaging.models import Conversation, PhoneNumber
        org = Organization.objects.create(name="Stages Org", slug="stages-org")
        user = User.objects.create_user(email="o@stages.test", password="pw-123456789", organization=org,
                                        role=User.Role.OWNER)
        c = Contact.objects.create(organization=org, phone="+16502530041", source="Direct",
                                   custom_fields={"stage": "Lost"})                 # an older stage still shows
        number = PhoneNumber.objects.create(organization=org, e164="+16502530042", is_active=True)
        conv = Conversation.objects.create(organization=org, contact=c, phone_number=number)
        self.client.force_login(user)
        for url in (f"/contacts/{c.id}/", f"/inbox/{conv.id}/"):
            page = self.client.get(url).content.decode()
            for label in ("📞 Called", "📵 No Answer", "📨 Voicemail", "🗣️ Talked", "🙅 Quoted - Not Interested",
                          "🏆 Sold"):
                self.assertIn(label, page, url)
            self.assertNotIn("Closed Won", page, url)
            self.assertNotIn("Wrong Number", page, url)
            self.assertNotIn("💬 Contacted", page, url)
            self.assertLess(page.index("📵 No Answer"), page.index("🗣️ Talked"), url)
            self.assertNotIn("Closed Lost", page, url)
            self.assertLess(page.index("📄 Quote Sent"), page.index("🙅 Quoted - Not Interested"), url)
            self.assertRegex(page, r'<option value="Lost" selected hidden data-shown="1">Lost</option>', url)
            self.assertIn('<option value="Lost" data-keep="1" data-plain="Lost" style="background-color:#c7d2fe;font-weight:600">Keep as Lost</option>', page)


class SelectAllLeadsTests(TestCase):
    """'Select all N leads' on the Leads page: bulk actions on every lead matching the filters, not just one page."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="All Org", slug="all-org")
        self.owner = User.objects.create_user(email="owner@all.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.lst = ContactList.objects.create(organization=self.org, name="Everquote")
        for i in range(30):
            c = Contact.objects.create(organization=self.org, phone=f"+141555506{i:02d}", first_name=f"Lead{i}",
                                       sms_status=Contact.SMSStatus.OPTED_IN)
            if i < 12:
                self.lst.contacts.add(c)
        self.stopped = Contact.objects.create(organization=self.org, phone="+14155550699", first_name="Stopped",
                                              sms_status=Contact.SMSStatus.OPTED_OUT)
        other = Organization.objects.create(name="Other All", slug="other-all")
        self.theirs = Contact.objects.create(organization=other, phone="+14155550698", first_name="Theirs")
        self.client.force_login(self.owner)
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def bulk(self, **data):
        return self.client.post("/contacts/bulk-action/", data, **self.ajax)

    def test_delete_all_removes_everyone_and_the_stop_stays_on_the_opt_out_list(self):
        from compliance.models import ConsentEvent, OptOut
        from compliance.services import record_consent
        record_consent(self.stopped, ConsentEvent.EventType.OPT_OUT, ConsentEvent.Source.KEYWORD, "Inbound STOP")
        r = self.bulk(action="delete", select_all="1")
        self.assertEqual(r.json()["count"], 31)
        self.assertFalse(Contact.objects.filter(organization=self.org).exists())
        self.assertTrue(OptOut.objects.filter(organization=self.org, phone="+14155550699").exists())
        self.assertTrue(Contact.objects.filter(id=self.theirs.id).exists())                      # other workspace untouched

    def test_select_all_follows_the_filters(self):
        r = self.bulk(action="delete", select_all="1", list=str(self.lst.id))
        self.assertEqual(r.json()["count"], 12)
        self.assertEqual(Contact.objects.filter(organization=self.org).count(), 19)
        r = self.bulk(action="delete", select_all="1", q="Lead2")       # Lead20..Lead29 (Lead2 was in the list)
        self.assertEqual(r.json()["count"], 10)
        target = ContactList.objects.create(organization=self.org, name="Rest")
        r = self.bulk(action="add_to_list", list_id=str(target.id), select_all="1")
        self.assertEqual(target.contacts.count(), 9)                    # 8 left + the opted-out one (adding is fine)

    def test_only_managers_can_and_nothing_without_a_selection(self):
        from core.models import User
        self.assertEqual(self.bulk(action="delete").status_code, 400)
        agent = User.objects.create_user(email="agent@all.test", password="pw-123456789", organization=self.org,
                                         role=User.Role.AGENT)
        self.client.force_login(agent)
        self.bulk(action="delete", select_all="1")
        self.assertEqual(Contact.objects.filter(organization=self.org).count(), 31)

    def test_page_offers_select_all_and_go_to_page(self):
        html = self.client.get("/contacts/?status=opted_in").content.decode()
        self.assertIn('data-total="30"', html)
        self.assertIn("Select all 30 leads", html)
        self.assertIn('id="goToPageInput"', html)
        self.assertIn('max="2"', html)
        self.assertIn('<input type="hidden" name="status" value="opted_in">', html)   # jumping keeps the filter
        page2 = self.client.get("/contacts/?status=opted_in&page=2").content.decode()
        self.assertIn('value="2"', page2)


class BulkDeleteListsAndFieldsTests(TestCase):
    """Tick several lead lists or custom fields and delete them at once."""

    def setUp(self):
        from core.models import User
        self.org = Organization.objects.create(name="Bulk Org", slug="bulk-org")
        self.owner = User.objects.create_user(email="owner@bulk.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.OWNER)
        self.agent = User.objects.create_user(email="agent@bulk.test", password="pw-123456789", organization=self.org,
                                              role=User.Role.AGENT)
        self.ajax = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"}

    def test_delete_several_lists_keeps_the_leads(self):
        a = ContactList.objects.create(organization=self.org, name="A")
        b = ContactList.objects.create(organization=self.org, name="B")
        keep = ContactList.objects.create(organization=self.org, name="Keep")
        lead = Contact.objects.create(organization=self.org, phone="+14155550801")
        a.contacts.add(lead)
        theirs = ContactList.objects.create(organization=Organization.objects.create(name="X", slug="x-bulk"), name="T")
        self.client.force_login(self.owner)
        html = self.client.get("/contacts/lists/").content.decode()
        self.assertIn('id="bulkSelectAll"', html)
        self.assertIn(f'class="bulk-row-cb rounded border-gray-300 text-brand-600 focus:ring-brand-500 cursor-pointer" value="{a.id}"', html)
        r = self.client.post("/contacts/lists/bulk-delete/", {"ids": [a.id, b.id, theirs.id]}, **self.ajax)
        self.assertEqual(r.json()["count"], 2)
        self.assertEqual(list(ContactList.objects.filter(organization=self.org)), [keep])
        self.assertTrue(ContactList.objects.filter(id=theirs.id).exists())          # another workspace's: untouched
        self.assertTrue(Contact.objects.filter(id=lead.id).exists())                # leads stay
        self.assertEqual(self.client.post("/contacts/lists/bulk-delete/", {}, **self.ajax).status_code, 400)

    def test_delete_several_fields_owners_and_admins_only(self):
        f1 = ContactField.objects.create(organization=self.org, key="savings", label="Savings")
        f2 = ContactField.objects.create(organization=self.org, key="vin", label="VIN")
        self.client.force_login(self.agent)
        self.client.post("/contacts/fields/bulk-delete/", {"ids": [f1.id, f2.id]}, **self.ajax)
        self.assertEqual(ContactField.objects.filter(organization=self.org).count(), 2)
        self.client.force_login(self.owner)
        self.assertIn('id="bulkSelectAll"', self.client.get("/contacts/fields/").content.decode())
        r = self.client.post("/contacts/fields/bulk-delete/", {"ids": [f1.id, f2.id]}, **self.ajax)
        self.assertEqual(r.json()["count"], 2)
        self.assertFalse(ContactField.objects.filter(organization=self.org).exists())


class KeepStageTests(TestCase):
    """A lead waiting for a person, dealt with, stage still right: "📄 Keep as <stage>" in the stage pickers (inbox,
    lead page) stops the "waiting for a person" reminders. Live: nothing else stopped them unless the agent texted,
    called, changed the stage or closed the chat."""

    def setUp(self):
        import re
        from datetime import timedelta

        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from messaging import reply_watch
        from messaging.models import Conversation, PhoneNumber
        self.re = re
        User = get_user_model()
        self.org = Organization.objects.create(name="Keep Stage Org", slug="keep-stage-org")
        self.user = User.objects.create_user(email="xander@keep.test", password="pw-123456789", organization=self.org,
                                             role=User.Role.OWNER, first_name="Xander")
        phone = PhoneNumber.objects.create(organization=self.org, e164="+14155550700", is_active=True)
        self.lead = Contact.objects.create(organization=self.org, phone="+14155550701", first_name="Jared",
                                           custom_fields={"stage": "Quote Sent"})
        self.conv = Conversation.objects.create(organization=self.org, contact=self.lead, phone_number=phone,
                                                status=Conversation.Status.NEEDS_HUMAN, assigned_to=self.user)
        reply_watch.on_handoff(self.conv, at=timezone.now() - timedelta(minutes=20))
        self.lead.refresh_from_db()
        self.stage_clock = self.lead.stage_changed_at
        self.client.force_login(self.user)

    def options(self, html, select_id):
        box = self.re.search(rf'<select id="{select_id}".*?</select>', html, self.re.S).group(0)
        return self.re.findall(r"<option([^>]*)>([^<]*)</option>", box)

    def waiting(self):
        self.conv.refresh_from_db()
        return self.conv.awaiting_reply_since is not None

    def keep(self):
        return self.client.post(f"/contacts/{self.lead.id}/stage/", {"stage": "Quote Sent", "keep": "1"},
                                HTTP_X_REQUESTED_WITH="XMLHttpRequest")

    def notes(self):
        from messaging.models import Message
        return list(Message.objects.filter(conversation=self.conv, body__startswith="🏷️").values_list("body", flat=True))

    def check_picker(self, url, select_id):
        from contacts.stages import LEAD_STAGES
        opts = self.options(self.client.get(url).content.decode(), select_id)
        shown = [(a, t) for a, t in opts if " hidden" not in a]
        # the same lines as always (the lead page has its "— Select Lead Stage —" too), one of them "Keep as"
        self.assertEqual(len([t for _, t in shown if "Select Lead Stage" not in t]), len(LEAD_STAGES))
        self.assertEqual([t for a, t in shown if 'data-keep="1"' in a], ["📄 Keep as Quote Sent"])   # its own icon
        self.assertEqual(len([a for a, _ in shown if 'data-keep="1"' in a and "background-color:#c7d2fe" in a]), 1)
        self.assertNotIn("📄 Quote Sent", [t for _, t in shown])
        # the box itself still shows the stage
        [(attrs, text)] = [(a, t) for a, t in opts if " selected" in a]
        self.assertIn("hidden", attrs)
        self.assertIn("Quote Sent", text)
        self.assertNotIn("Keep", text)

    def test_the_inbox_picker_and_the_lead_page_show_keep_as(self):
        self.check_picker(f"/inbox/{self.conv.id}/", "dossier-stage-select")
        self.check_picker(f"/contacts/{self.lead.id}/", "contact-stage-select")

    def test_keep_as_is_there_when_nothing_is_waiting_and_changes_nothing(self):
        from messaging.reply_watch import on_agent_reply
        self.conv.refresh_from_db()
        on_agent_reply(self.conv)
        self.assertFalse(self.waiting())
        self.check_picker(f"/inbox/{self.conv.id}/", "dossier-stage-select")
        self.check_picker(f"/contacts/{self.lead.id}/", "contact-stage-select")
        r = self.keep()
        self.assertEqual((r.json()["status"], r.json()["stage"]), ("success", "Quote Sent"))
        self.assertEqual(self.notes(), ["🏷️ Stage kept as Quote Sent by Xander."])   # who checked it, still
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.stage_changed_at, self.stage_clock)

    def test_no_keep_as_before_the_lead_has_a_stage(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={})
        opts = self.options(self.client.get(f"/contacts/{self.lead.id}/").content.decode(), "contact-stage-select")
        self.assertFalse([t for _, t in opts if "Keep" in t])
        self.assertEqual([t for a, t in opts if " selected" in a], ["— Select Lead Stage —"])
        # (the inbox counts no stage as New Lead)
        opts = self.options(self.client.get(f"/inbox/{self.conv.id}/").content.decode(), "dossier-stage-select")
        self.assertEqual([t for a, t in opts if 'data-keep="1"' in a], ["🟢 Keep as New Lead"])

    def test_a_custom_stage_gets_keep_as_too(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"stage": "Intake"})
        opts = self.options(self.client.get(f"/contacts/{self.lead.id}/").content.decode(), "contact-stage-select")
        self.assertEqual([t for a, t in opts if 'data-keep="1"' in a], ["Keep as Intake"])
        self.assertEqual([t for a, t in opts if " selected" in a], ["Intake"])

    def test_keep_as_stops_the_reminders_and_changes_nothing_else(self):
        r = self.keep()
        self.assertEqual((r.status_code, r.json()["status"], r.json()["stage"]), (200, "success", "Quote Sent"))
        self.assertFalse(self.waiting())
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.custom_fields["stage"], "Quote Sent")
        self.assertEqual(self.lead.stage_changed_at, self.stage_clock)       # the quote follow-ups keep their clock
        self.assertEqual(self.notes(), ["🏷️ Stage kept as Quote Sent by Xander."])
        self.keep()                                                          # picked again: said again
        self.assertEqual(self.notes(), ["🏷️ Stage kept as Quote Sent by Xander."] * 2)

    def test_a_new_text_starts_them_again(self):
        from messaging import reply_watch
        from messaging.models import Message
        self.keep()
        msg = Message.objects.create(organization=self.org, conversation=self.conv,
                                     direction=Message.Direction.INBOUND, body="Any update?")
        reply_watch.on_lead_reply(self.conv, msg)
        self.assertTrue(self.waiting())

    def test_someone_changed_it_meanwhile_theirs_stays(self):
        Contact.objects.filter(pk=self.lead.pk).update(custom_fields={"stage": "Sold"})
        r = self.keep()                                                      # an old page still said Quote Sent
        self.assertEqual(r.json()["stage"], "Sold")
        self.lead.refresh_from_db()
        self.assertEqual(self.lead.custom_fields["stage"], "Sold")
        self.assertFalse(self.waiting())

    def test_saving_the_lead_form_to_fix_a_typo_doesnt_stop_them(self):
        from django.urls import reverse
        self.client.post(reverse("contacts:edit", args=[self.lead.id]),
                         {"phone": "+14155550701", "first_name": "Jared", "email": "jared@example.com"})
        self.lead.refresh_from_db()
        self.assertEqual((self.lead.email, self.lead.custom_fields["stage"]), ("jared@example.com", "Quote Sent"))
        self.assertTrue(self.waiting())
        self.assertEqual(self.notes(), [])

    def test_changing_the_stage_still_stops_them(self):
        self.client.post(f"/contacts/{self.lead.id}/stage/", {"stage": "Sold"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
        self.assertFalse(self.waiting())
        self.assertEqual(self.notes(), ["🏷️ Stage changed from Quote Sent to Sold by Xander."])

    def test_both_pages_send_keep_when_it_is_picked(self):
        inbox = self.client.get(f"/inbox/{self.conv.id}/").content.decode()
        self.assertIn("updateLeadStage(this.value, this.selectedOptions[0] && this.selectedOptions[0].dataset.keep", inbox)
        self.assertIn('if (keep) formData.append("keep", "1")', inbox)
        page = self.client.get(f"/contacts/{self.lead.id}/").content.decode()
        self.assertIn("updateContactLeadStage(this.value, this.selectedOptions[0] && this.selectedOptions[0].dataset.keep",
                      page)
        self.assertIn("if (keep) fields.keep = '1'", page)
