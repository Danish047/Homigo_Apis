"""Requirement list of 12 Dec 2026: partner pricing + visit charge, plan service limit, first-booking coupon,
required work description, payment-taken check, coworker-only travel start, support numbers, admin earning."""
from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.bookings.models import Booking
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner, Coworker, PartnerService

from .helpers import login, make_live_partner

NOTE = "Bathroom tap leaking and the flush is not working."


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class RequirementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)
        cls.qf = AreaPartner.objects.get(display_name="QuickFix Home Services")
        cls.plumber = Service.objects.get(name="Plumber")

    def setUp(self):
        self.cust = login("9000000005")
        self.addr = self.cust.get("/api/v1/addresses/").data[0]["id"]
        self.item = self.qf.rate_card.filter(service_item__service=self.plumber).order_by("price").first()

    def slot(self, days=1, hour=11):
        t = timezone.localtime() + timedelta(days=days)
        return t.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat()

    def book(self, items=None, **extra):
        items = [{"service_item": self.item.service_item_id}] if items is None else items
        body = {"notes": NOTE, "service_id": self.plumber.id, "partner_id": self.qf.id, "address_id": self.addr,
                "items": items, "scheduled_start": self.slot(), "payment_mode": "cash", **extra}
        return self.cust.post("/api/v1/bookings/", body, format="json")

    def set_visit(self, amount):
        PartnerService.objects.filter(partner=self.qf, service=self.plumber).update(visit_charge=amount)

    # ---- pricing -------------------------------------------------------
    def test_visit_charge_is_adjusted_when_work_is_bigger(self):
        self.set_visit(Decimal("150"))
        self.item.price = Decimal("400")
        self.item.save()
        r = self.book()
        self.assertEqual(r.status_code, 201, r.data)
        self.assertEqual(Decimal(r.data["visit_charge"]), Decimal("150.00"))
        self.assertEqual(Decimal(r.data["visit_charge_due"]), Decimal("0.00"))  # absorbed in the work
        b = Booking.objects.get(pk=r.data["id"])
        self.assertEqual(b.total, b.subtotal + b.convenience_fee + b.tax)

    def test_visit_only_booking_charges_visit_until_work_is_added(self):
        self.set_visit(Decimal("150"))
        r = self.book(items=[])
        self.assertEqual(r.status_code, 201, r.data)
        b = Booking.objects.get(pk=r.data["id"])
        self.assertEqual(b.total, Decimal("150.00") + b.convenience_fee + b.tax)
        # work found on site: coworker adds it, customer approves -> visit charge adjusted in it
        partner = login("9000000002")
        partner.post(f"/api/v1/bookings/{b.id}/accept/")
        cw = Coworker.objects.filter(partner=self.qf, skills=self.plumber).first()
        partner.post(f"/api/v1/bookings/{b.id}/assign/", {"coworker_ids": [cw.id]}, format="json")
        pro = login(cw.phone)
        pro.post(f"/api/v1/bookings/{b.id}/on-the-way/")
        pro.post(f"/api/v1/bookings/{b.id}/arrived/")
        pro.post(f"/api/v1/bookings/{b.id}/start/", {"otp": b.start_otp}, format="json")
        r = pro.post(f"/api/v1/bookings/{b.id}/addons/", {"name": "Replace flush valve", "price": "350", "is_material": False},
                     format="json")
        addon = [i for i in r.data["items"] if i["is_addon"]][0]
        self.cust.post(f"/api/v1/bookings/{b.id}/addons/{addon['id']}/approve/")
        b.refresh_from_db()
        self.assertEqual(b.total, Decimal("350.00") + b.convenience_fee + b.tax)

    def test_no_items_and_no_visit_charge_is_refused(self):
        self.set_visit(0)
        self.assertEqual(self.book(items=[]).data["code"], "NO_ITEMS")

    def test_partner_sets_visit_charge_and_starting_price_comes_from_partners(self):
        p = login("9000000002")
        ps = PartnerService.objects.get(partner=self.qf, service=self.plumber)
        r = p.patch(f"/api/v1/partner/services/{ps.id}/", {"visit_charge": "99"}, format="json")
        self.assertEqual(Decimal(r.data["visit_charge"]), Decimal("99.00"))
        avail = self.cust.get(f"/api/v1/services/{self.plumber.id}/availability/?lat=28.625&lng=77.218").data
        self.assertEqual(Decimal(str(avail["partner"]["visit_charge"])), Decimal("99.00"))
        s = self.cust.get(f"/api/v1/services/{self.plumber.id}/").data
        cheapest = min(r.price for r in self.qf.rate_card.filter(service_item__service=self.plumber))
        self.assertEqual(Decimal(str(s["starting_price"])), cheapest)

    # ---- customer ------------------------------------------------------
    def test_work_description_is_required(self):
        r = self.book(notes="fix")
        self.assertEqual(r.status_code, 400)
        self.assertIn("notes", r.data["field_errors"])

    def test_first_booking_coupon_not_valid_after_first_booking(self):
        self.assertEqual(self.book().status_code, 201)  # first booking without the coupon
        r = self.cust.post("/api/v1/bookings/price-preview/", {
            "service_id": self.plumber.id, "partner_id": self.qf.id, "coupon_code": "WELCOME100",
            "items": [{"service_item": self.item.service_item_id, "quantity": 5}]}, format="json")
        self.assertIn("first booking", str(r.data))

    def test_support_numbers_are_public(self):
        AppSetting.objects.create(key="support_phone", value="18001234567")
        r = self.client.get("/api/v1/public/support/")
        self.assertEqual(r.json()["support_phone"], "18001234567")
        self.assertEqual(r.json()["emergency_phone"], "112")

    # ---- partner / coworker -------------------------------------------
    def test_plan_limits_how_many_services_a_partner_offers(self):
        p = make_live_partner("9444400001", "One Service Co", 28.6260, 77.2190)  # basic plan = 1 service
        c = login("9444400001")
        elec = Service.objects.get(name="Electrician")
        r = c.post("/api/v1/partner/services/", {"service": elec.id}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (403, "PLAN_SERVICE_LIMIT"))
        self.assertEqual(PartnerService.objects.filter(partner=p, is_active=True).count(), 1)

    def test_only_coworker_starts_travel_and_cash_job_needs_payment_taken(self):
        b = Booking.objects.get(pk=self.book().data["id"])
        partner = login("9000000002")
        partner.post(f"/api/v1/bookings/{b.id}/accept/")
        cw = Coworker.objects.filter(partner=self.qf, skills=self.plumber).first()
        r = partner.post(f"/api/v1/bookings/{b.id}/assign/", {"coworker_ids": [cw.id]}, format="json")
        self.assertEqual(r.data["status"], "assigned")
        self.assertEqual(partner.post(f"/api/v1/bookings/{b.id}/on-the-way/").status_code, 403)
        pro = login(cw.phone)
        self.assertEqual(pro.post(f"/api/v1/bookings/{b.id}/on-the-way/").data["status"], "on_the_way")
        pro.post(f"/api/v1/bookings/{b.id}/arrived/")
        pro.post(f"/api/v1/bookings/{b.id}/start/", {"otp": b.start_otp}, format="json")
        r = pro.post(f"/api/v1/bookings/{b.id}/complete/", {"otp": b.end_otp}, format="json")
        self.assertEqual(r.data["code"], "PAYMENT_NOT_CONFIRMED")
        r = pro.post(f"/api/v1/bookings/{b.id}/complete/", {"otp": b.end_otp, "payment_collected": True}, format="json")
        self.assertEqual(r.data["status"], "completed")
        self.assertTrue(r.data["cash_collected"])

    # ---- admin ---------------------------------------------------------
    def test_admin_sees_platform_earning_per_booking(self):
        bid = self.book().data["id"]
        admin = login("9000000001")
        from apps.accounts.models import User
        User.objects.filter(phone="9000000001").update(user_type="admin")
        data = admin.get(f"/api/v1/bookings/{bid}/").data
        self.assertIn("platform_earning", data)
        self.assertFalse(data["platform_earning"]["final"])
        self.assertNotIn("platform_earning", self.cust.get(f"/api/v1/bookings/{bid}/").data)
