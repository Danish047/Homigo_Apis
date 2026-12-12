"""Broadcast dispatch. Prices come from each partner's own rate card, so a customer always books a chosen
partner; when that partner rejects (or misses the SLA) the job is offered to the nearest other partners."""
from datetime import timedelta

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.bookings.models import Booking, BookingOffer
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner

from .helpers import login, make_live_partner

NOTE = "Kitchen tap is leaking, please check and fix it."


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class BroadcastTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)
        cls.quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")  # 28.6315, 77.2167
        cls.near = make_live_partner("9111100001", "Near Plumbing", 28.6260, 77.2190)  # ~0.3 km from customer
        cls.far = make_live_partner("9111100002", "Far Plumbing", 28.6600, 77.2300)  # ~4 km

    def setUp(self):
        self.cust = login("9000000005")
        self.plumber = Service.objects.get(name="Plumber")
        self.item = self.quickfix.rate_card.filter(service_item__service=self.plumber).first().service_item
        self.addr = self.cust.get("/api/v1/addresses/").data[0]["id"]

    def slot(self, hour=11):
        t = timezone.localtime() + timedelta(days=1)
        return t.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat()

    def book(self, **extra):
        body = {"notes": NOTE, "service_id": self.plumber.id, "partner_id": self.quickfix.id, "address_id": self.addr,
                "items": [{"service_item": self.item.id}], "scheduled_start": self.slot(), "payment_mode": "cash", **extra}
        r = self.cust.post("/api/v1/bookings/", body, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        return r.data

    def rejected_by_quickfix(self, **extra):
        """Customer books QuickFix, QuickFix rejects -> the booking is broadcast to the others."""
        b = self.book(**extra)
        login("9000000002").post(f"/api/v1/bookings/{b['id']}/reject/", {"reason": "Busy"}, format="json")
        return Booking.objects.get(pk=b["id"])

    def test_booking_and_price_need_a_chosen_partner(self):
        body = {"notes": NOTE, "service_id": self.plumber.id, "address_id": self.addr,
                "items": [{"service_item": self.item.id}], "scheduled_start": self.slot()}
        r = self.cust.post("/api/v1/bookings/", body, format="json")
        self.assertEqual(r.data["code"], "PARTNER_REQUIRED")
        p = self.cust.post("/api/v1/bookings/price-preview/", {"service_id": self.plumber.id,
                                                               "items": [{"service_item": self.item.id}]}, format="json")
        self.assertEqual(p.data["code"], "PARTNER_REQUIRED")

    def test_rejected_booking_goes_to_nearest_others_and_first_accept_wins(self):
        booking = self.rejected_by_quickfix()
        self.assertEqual((booking.status, booking.dispatch_mode), ("searching", "broadcast"))
        offers = list(booking.offers.order_by("distance_km"))
        self.assertEqual([o.partner for o in offers], [self.near, self.far])  # nearest first, QuickFix excluded
        near = login("9111100001")
        reqs = near.get("/api/v1/partner/job-requests/").data
        self.assertNotIn("12, Janpath", str(reqs[0]))  # exact address hidden before acceptance
        r = near.post(f"/api/v1/partner/job-requests/{reqs[0]['id']}/accept/")
        self.assertEqual((r.data["status"], r.data["partner_name"]), ("confirmed", "Near Plumbing"))
        far = login("9111100002")
        late = far.post(f"/api/v1/partner/job-requests/{offers[1].id}/accept/")
        self.assertEqual((late.status_code, late.data["code"]), (409, "OFFER_NOT_AVAILABLE"))
        self.assertEqual(far.get(f"/api/v1/bookings/{booking.id}/").status_code, 404)

    def test_round_timeout_moves_to_next_batch_then_cancels_as_no_pro_available(self):
        AppSetting.objects.create(key="broadcast_batch_size", value=1)
        AppSetting.objects.create(key="broadcast_max_rounds", value=2)
        booking = self.rejected_by_quickfix()
        self.assertEqual(booking.offers.get().partner, self.near)
        Booking.objects.filter(pk=booking.id).update(sla_due_at=timezone.now() - timedelta(minutes=1))
        call_command("process_sla", verbosity=0)
        self.assertEqual(BookingOffer.objects.get(booking=booking, round=2).partner, self.far)
        Booking.objects.filter(pk=booking.id).update(sla_due_at=timezone.now() - timedelta(minutes=1))
        call_command("process_sla", verbosity=0)
        data = self.cust.get(f"/api/v1/bookings/{booking.id}/").data
        self.assertEqual(data["status"], "cancelled")
        self.assertTrue(data["no_pro_available"])
        self.assertEqual(data["status_label"], "No professional available")

    def test_all_decline_finally_cancels(self):
        booking = self.rejected_by_quickfix()
        for phone in ("9111100001", "9111100002"):
            c = login(phone)
            for req in c.get("/api/v1/partner/job-requests/").data:
                c.post(f"/api/v1/partner/job-requests/{req['id']}/decline/", {"reason": "busy"}, format="json")
        self.assertEqual(Booking.objects.get(pk=booking.id).status, "cancelled")

    def test_cash_booking_skips_partners_that_do_not_take_cash(self):
        online_only = make_live_partner("9111100003", "Online Only", 28.6252, 77.2181, accepts_cash=False)
        booking = self.rejected_by_quickfix()
        self.assertFalse(BookingOffer.objects.filter(booking=booking, partner=online_only).exists())

    def test_partner_slots(self):
        day = (timezone.localdate() + timedelta(days=1)).isoformat()
        r = self.cust.get(f"/api/v1/slots/?service_id={self.plumber.id}&date={day}&partner_id={self.quickfix.id}")
        self.assertTrue(any(s["available"] for s in r.data["slots"]))
        today = timezone.localdate().isoformat()
        r = self.cust.get(f"/api/v1/slots/?service_id={self.plumber.id}&date={today}&partner_id={self.quickfix.id}")
        past = [s for s in r.data["slots"] if s["reason"] == "past"]
        self.assertTrue(all(not s["available"] for s in past))

    def test_cancel_while_searching_closes_offers(self):
        booking = self.rejected_by_quickfix()
        r = self.cust.post(f"/api/v1/bookings/{booking.id}/cancel/", {"reason": "changed plan"}, format="json")
        self.assertEqual((r.data["status"], r.data["cancellation_fee"]), ("cancelled", "0.00"))
        self.assertFalse(BookingOffer.objects.filter(booking=booking, status="pending").exists())
