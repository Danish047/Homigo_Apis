"""Customer gaps (Dec 15): reschedule, rework (warranty), invoice, cancelled tab, service reviews,
'Notify me' leads, public contact, consent / referral at signup, account deletion."""
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.bookings.models import Booking
from apps.catalogue.models import Service, ServiceLead
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner, Coworker
from apps.reviews.models import Review
from apps.support.models import ContactMessage

from .helpers import login

NOTE = "Kitchen tap is leaking, please check and fix it."


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class CustomerGapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)
        cls.quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")
        cls.plumber = Service.objects.get(name="Plumber")

    def setUp(self):
        self.cust = login("9000000005")
        self.addr = self.cust.get("/api/v1/addresses/").data[0]["id"]

    def slot(self, days=1, hour=11):
        t = timezone.localtime() + timedelta(days=days)
        return t.replace(hour=hour, minute=0, second=0, microsecond=0)

    def book(self, start=None):
        item = self.quickfix.rate_card.filter(service_item__service=self.plumber).order_by("price").first().service_item_id
        r = self.cust.post("/api/v1/bookings/", {
            "notes": NOTE, "service_id": self.plumber.id, "partner_id": self.quickfix.id, "address_id": self.addr,
            "items": [{"service_item": item, "quantity": 1}], "scheduled_start": (start or self.slot()).isoformat(),
            "payment_mode": "cash"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return r.data["id"]

    def complete(self, bid):
        partner = login("9000000002")
        self.assertEqual(partner.post(f"/api/v1/bookings/{bid}/accept/").status_code, 200)
        cw = Coworker.objects.filter(partner=self.quickfix, skills=self.plumber, status="active").first()
        partner.post(f"/api/v1/bookings/{bid}/assign/", {"coworker_ids": [cw.id]}, format="json")
        pro = login(cw.phone)
        b = Booking.objects.get(pk=bid)
        for step in ("on-the-way", "arrived"):
            self.assertEqual(pro.post(f"/api/v1/bookings/{bid}/{step}/").status_code, 200)
        pro.post(f"/api/v1/bookings/{bid}/start/", {"otp": b.start_otp}, format="json")
        r = pro.post(f"/api/v1/bookings/{bid}/complete/", {"otp": b.end_otp, "payment_collected": True}, format="json")
        self.assertEqual(r.data["status"], "completed", r.data)
        self.cust = login("9000000005")

    # ---- reschedule -----------------------------------------------------
    def test_reschedule_twice_then_blocked(self):
        bid = self.book()
        d = self.cust.get(f"/api/v1/bookings/{bid}/").data
        self.assertTrue(d["reschedule"]["allowed"])
        self.assertEqual(d["reschedule"]["left"], 2)
        for hour in (13, 15):
            r = self.cust.post(f"/api/v1/bookings/{bid}/reschedule/", {"scheduled_start": self.slot(hour=hour).isoformat()}, format="json")
            self.assertEqual(r.status_code, 200, r.data)
            self.assertEqual(timezone.localtime(Booking.objects.get(pk=bid).scheduled_start).hour, hour)
        r = self.cust.post(f"/api/v1/bookings/{bid}/reschedule/", {"scheduled_start": self.slot(hour=17).isoformat()}, format="json")
        self.assertEqual(r.data["code"], "RESCHEDULE_NOT_ALLOWED")
        self.assertFalse(self.cust.get(f"/api/v1/bookings/{bid}/").data["reschedule"]["allowed"])

    def test_reschedule_closed_close_to_slot(self):
        bid = self.book()
        Booking.objects.filter(pk=bid).update(scheduled_start=timezone.now() + timedelta(minutes=90),
                                              scheduled_end=timezone.now() + timedelta(minutes=150))
        r = self.cust.post(f"/api/v1/bookings/{bid}/reschedule/", {"scheduled_start": self.slot(hour=15).isoformat()}, format="json")
        self.assertEqual(r.data["code"], "RESCHEDULE_NOT_ALLOWED")

    def test_reschedule_releases_busy_professional(self):
        bid = self.book()
        partner = login("9000000002")
        partner.post(f"/api/v1/bookings/{bid}/accept/")
        cw = Coworker.objects.filter(partner=self.quickfix, skills=self.plumber, status="active").first()
        partner.post(f"/api/v1/bookings/{bid}/assign/", {"coworker_ids": [cw.id]}, format="json")
        self.cust = login("9000000005")
        r = self.cust.post(f"/api/v1/bookings/{bid}/reschedule/", {"scheduled_start": self.slot(days=2).isoformat()}, format="json")
        self.assertEqual(r.status_code, 200, r.data)
        self.assertIn(r.data["status"], ("assigned", "confirmed"))

    def test_only_customer_can_reschedule(self):
        bid = self.book()
        r = login("9000000002").post(f"/api/v1/bookings/{bid}/reschedule/", {"scheduled_start": self.slot(hour=15).isoformat()}, format="json")
        self.assertEqual(r.status_code, 403)

    # ---- cancelled tab ----------------------------------------------------
    def test_cancelled_bucket(self):
        bid = self.book()
        self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Plans changed"}, format="json")
        ids = [b["id"] for b in self.cust.get("/api/v1/bookings/?bucket=cancelled").data["results"]]
        self.assertIn(bid, ids)
        upcoming = [b["id"] for b in self.cust.get("/api/v1/bookings/?bucket=upcoming").data["results"]]
        self.assertNotIn(bid, upcoming)

    # ---- invoice + rework -------------------------------------------------
    def test_invoice_only_after_completion(self):
        bid = self.book()
        self.assertEqual(self.cust.get(f"/api/v1/bookings/{bid}/invoice/").data["code"], "INVOICE_NOT_READY")
        self.complete(bid)
        r = self.cust.get(f"/api/v1/bookings/{bid}/invoice/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        other = login("9000000099")
        self.assertEqual(other.get(f"/api/v1/bookings/{bid}/invoice/").status_code, 404)

    def test_rework_within_warranty_creates_zero_value_booking(self):
        bid = self.book()
        self.complete(bid)
        d = self.cust.get(f"/api/v1/bookings/{bid}/").data
        self.assertTrue(d["rework"]["allowed"], d["rework"])
        r = self.cust.post(f"/api/v1/bookings/{bid}/rework/", {"issue": "Tap is leaking again",
                                                                "scheduled_start": self.slot(days=2).isoformat()}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        rw = Booking.objects.get(pk=r.data["id"])
        self.assertEqual((rw.parent_booking_id, rw.total, rw.partner_id, rw.status), (bid, 0, self.quickfix.id, "pending_acceptance"))
        self.assertEqual(r.data["parent_booking_no"], Booking.objects.get(pk=bid).booking_no)
        again = self.cust.post(f"/api/v1/bookings/{bid}/rework/", {"issue": "Still leaking",
                                                                    "scheduled_start": self.slot(days=3).isoformat()}, format="json")
        self.assertEqual(again.data["code"], "REWORK_NOT_ALLOWED")

    def test_rework_after_warranty_is_refused(self):
        bid = self.book()
        self.complete(bid)
        Booking.objects.filter(pk=bid).update(completed_at=timezone.now() - timedelta(days=30))
        r = self.cust.post(f"/api/v1/bookings/{bid}/rework/", {"issue": "Leaking again",
                                                                "scheduled_start": self.slot(days=2).isoformat()}, format="json")
        self.assertEqual(r.data["code"], "REWORK_NOT_ALLOWED")

    # ---- service page -----------------------------------------------------
    def test_service_reviews_are_public_and_summarised(self):
        bid = self.book()
        self.complete(bid)
        b = Booking.objects.get(pk=bid)
        Review.objects.create(booking=b, customer=b.customer, partner=b.partner, rating_partner=5, comment="Quick and neat")
        r = self.client.get(f"/api/v1/services/{self.plumber.id}/reviews/")
        self.assertEqual(r.status_code, 200)
        self.assertEqual((r.data["count"], r.data["average"], r.data["breakdown"]["5"]), (1, 5.0, 1))
        self.assertNotIn(b.customer.phone, str(r.data))

    def test_notify_me_lead_is_saved_once(self):
        body = {"phone": "9812345678", "latitude": "26.85", "longitude": "80.95", "area": "Lucknow", "pincode": "226001"}
        r1 = self.client.post(f"/api/v1/services/{self.plumber.id}/notify-me/", body, format="json")
        r2 = self.client.post(f"/api/v1/services/{self.plumber.id}/notify-me/", body, format="json")
        self.assertEqual((r1.status_code, r2.status_code), (201, 200))
        self.assertEqual(ServiceLead.objects.count(), 1)
        bad = self.client.post(f"/api/v1/services/{self.plumber.id}/notify-me/", {**body, "phone": "12345"}, format="json")
        self.assertEqual(bad.status_code, 400)

    def test_service_has_inclusions_and_exclusions(self):
        Service.objects.filter(pk=self.plumber.id).update(inclusions=["Inspection"], exclusions=["Spare parts"])
        d = self.client.get(f"/api/v1/services/{self.plumber.id}/").data
        self.assertEqual((d["inclusions"], d["exclusions"]), (["Inspection"], ["Spare parts"]))

    # ---- contact / company ------------------------------------------------
    def test_public_contact_message_and_company_details(self):
        AppSetting.objects.create(key="company_legal_name", value="Homigo Services Pvt Ltd")
        self.assertEqual(self.client.get("/api/v1/public/support/").data["company_legal_name"], "Homigo Services Pvt Ltd")
        r = self.client.post("/api/v1/public/contact/", {"name": "Asha", "phone": "9876543210", "topic": "feedback",
                                                         "message": "Great service!"}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(ContactMessage.objects.get().status, "new")

    # ---- signup consent / referral / deletion -----------------------------
    def test_signup_records_consent_referral_and_whatsapp(self):
        referrer = User.objects.get(phone="9000000005")
        from django.core.cache import cache
        cache.clear()
        otp = self.client.post("/api/v1/auth/otp/send/", {"phone": "9811111111"}, format="json").data["debug_otp"]
        r = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9811111111", "otp": otp, "first_name": "Ravi",
                                                          "referral_code": referrer.referral_code, "whatsapp_opt_in": True},
                             format="json")
        self.assertEqual(r.status_code, 201, r.data)
        u = User.objects.get(phone="9811111111")
        self.assertEqual(u.referred_by, referrer)
        self.assertTrue(u.whatsapp_opt_in)
        self.assertIsNotNone(u.terms_accepted_at)
        self.assertNotEqual(u.referral_code, "")

    def test_bad_referral_code_is_refused(self):
        from django.core.cache import cache
        cache.clear()
        otp = self.client.post("/api/v1/auth/otp/send/", {"phone": "9822222222"}, format="json").data["debug_otp"]
        r = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9822222222", "otp": otp, "referral_code": "NOPE00"},
                             format="json")
        self.assertEqual(r.data["code"], "INVALID_REFERRAL")

    def test_delete_account_blocked_with_open_booking_then_erases(self):
        bid = self.book()
        r = self.cust.post("/api/v1/me/delete/", {"confirm": "DELETE"}, format="json")
        self.assertEqual(r.data["code"], "OPEN_BOOKINGS")
        self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Plans changed"}, format="json")
        self.assertEqual(self.cust.post("/api/v1/me/delete/", {"confirm": "nope"}, format="json").data["code"], "CONFIRM_REQUIRED")
        r = self.cust.post("/api/v1/me/delete/", {"confirm": "DELETE"}, format="json")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(User.objects.filter(phone="9000000005").exists())
        self.assertEqual(Booking.objects.get(pk=bid).customer.first_name, "Deleted")
        self.assertEqual(self.cust.get("/api/v1/me/").status_code, 401)

    def test_public_policy_numbers(self):
        AppSetting.objects.create(key="late_cancel_fee", value=149)
        d = self.client.get("/api/v1/public/policy/").data
        self.assertEqual((d["late_cancel_fee"], d["reschedule_free_count"]), (149, 2))
