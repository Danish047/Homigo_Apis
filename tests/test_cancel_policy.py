"""Late cancel / no-show policy: fee by status and job value, compensation for the professional,
cash fees carried to the next booking, and backfill of the freed slot."""
from datetime import timedelta
from decimal import Decimal

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import Address, User
from apps.bookings.models import Booking, BookingOffer, CustomerDue
from apps.catalogue.models import Service
from apps.core.models import AppSetting
from apps.partners.models import AreaPartner, Coworker
from apps.payments.models import WalletTransaction

from .helpers import login, make_live_partner

NOTE = "Kitchen tap is leaking, please check and fix it."


def wallet_sum(partner, kind):
    return sum((t.amount for t in WalletTransaction.objects.filter(wallet__partner=partner, kind=kind)), Decimal("0"))


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock")
class CancelPolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)  # tests book for tomorrow and travel now
        cls.quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")

    def setUp(self):
        self.cust = login("9000000005")
        self.addr = self.cust.get("/api/v1/addresses/").data[0]["id"]

    def slot(self, hour=11):
        t = timezone.localtime() + timedelta(days=1)
        return t.replace(hour=hour, minute=0, second=0, microsecond=0).isoformat()

    def book_direct(self, partner, service_name="Plumber", mode="cash", qty=1, client=None, addr=None):
        client, addr = client or self.cust, addr or self.addr
        svc = Service.objects.get(name=service_name)
        item = partner.rate_card.filter(service_item__service=svc).order_by("price").first().service_item_id
        r = client.post("/api/v1/bookings/", {"notes": NOTE, "service_id": svc.id, "partner_id": partner.id, "address_id": addr,
                                              "items": [{"service_item": item, "quantity": qty}],
                                              "scheduled_start": self.slot(), "payment_mode": mode}, format="json")
        self.assertEqual(r.status_code, 201, r.data)
        if mode == "online":
            pay = client.post("/api/v1/payments/initiate/", {"purpose": "booking", "booking_id": r.data["id"]}, format="json").data
            client.post("/api/v1/payments/verify/", {"payment_id": pay["payment_id"]}, format="json")
        return r.data["id"]

    def dispatch(self, bid, partner_phone, upto="on-the-way"):
        """Partner accepts and assigns; the professional travels (and arrives)."""
        partner = login(partner_phone)
        self.assertEqual(partner.post(f"/api/v1/bookings/{bid}/accept/").status_code, 200)
        b = Booking.objects.get(pk=bid)
        cw = Coworker.objects.filter(partner=b.partner, skills=b.service, status="active").first()
        r = partner.post(f"/api/v1/bookings/{bid}/assign/", {"coworker_ids": [cw.id]}, format="json")
        self.assertEqual(r.data["status"], "assigned", r.data)
        pro = login(cw.phone)
        if upto in ("on-the-way", "arrived"):
            self.assertEqual(pro.post(f"/api/v1/bookings/{bid}/on-the-way/").status_code, 200)
        if upto == "arrived":
            self.assertEqual(pro.post(f"/api/v1/bookings/{bid}/arrived/").status_code, 200)
        return pro

    def cancel_paying(self, bid, reason="Not needed", client=None):
        """Customer cancels; if a fee is due it must be paid first, then the booking is cancelled."""
        client = client or self.cust
        r = client.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": reason}, format="json")
        if r.status_code == 402:
            self.assertEqual(r.data["code"], "CANCEL_FEE_REQUIRED")
            self.assertEqual(Booking.objects.get(pk=bid).status not in ("cancelled",), True)  # nothing cancelled yet
            pay = client.post("/api/v1/payments/initiate/", {"purpose": "cancel_fee", "booking_id": bid, "reason": reason},
                              format="json")
            self.assertEqual(pay.status_code, 200, pay.data)
            v = client.post("/api/v1/payments/verify/", {"payment_id": pay.data["payment_id"]}, format="json")
            self.assertEqual(v.data["status"], "success", v.data)
            return client.get(f"/api/v1/bookings/{bid}/").data
        self.assertEqual(r.status_code, 200, r.data)
        return r.data

    def expected_fee(self, bid, pct):
        b = Booking.objects.get(pk=bid)
        value = b.subtotal + b.visit_charge + b.addons_total + b.supplies_charge - b.discount
        base = b.visit_charge or Decimal("99")
        return min(max(base, (value * pct / 100).quantize(Decimal("0.01"))), Decimal("500"))

    # ------------------------------------------------------------------
    def test_cash_cancel_requires_paying_fee_first_then_cancels_and_credits_partner(self):
        bid = self.book_direct(self.quickfix, qty=3)
        self.dispatch(bid, "9000000002")
        fee = self.expected_fee(bid, 20)
        prev = self.cust.get(f"/api/v1/bookings/{bid}/cancel-preview/").data
        self.assertEqual((Decimal(str(prev["fee"])), Decimal(str(prev["pay_now"]))), (fee, fee))
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Not home"}, format="json")
        self.assertEqual((r.status_code, r.data["code"]), (402, "CANCEL_FEE_REQUIRED"))
        self.assertEqual(Booking.objects.get(pk=bid).status, "on_the_way")  # not cancelled without payment
        b = self.cancel_paying(bid, "Not home")
        self.assertEqual(b["status"], "cancelled")
        self.assertEqual(Decimal(b["cancellation_fee"]), fee)
        self.assertEqual(b["cancel_reason"], "Not home")
        self.assertFalse(CustomerDue.objects.exists())
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), (fee * 80 / 100).quantize(Decimal("0.01")))

    def test_no_show_due_is_added_to_next_booking_and_paid_to_partner(self):
        bid = self.book_direct(self.quickfix, qty=2)
        pro = self.dispatch(bid, "9000000002", upto="arrived")
        pro.post(f"/api/v1/bookings/{bid}/no-show/")
        fee = CustomerDue.objects.get(source_booking_id=bid).amount
        nid = self.book_direct(self.quickfix, service_name="Electrician")
        nb = Booking.objects.get(pk=nid)
        self.assertEqual(nb.previous_dues, fee)
        pro = self.dispatch(nid, "9000000002", upto="arrived")
        pro.post(f"/api/v1/bookings/{nid}/start/", {"otp": nb.start_otp}, format="json")
        r = pro.post(f"/api/v1/bookings/{nid}/complete/", {"otp": nb.end_otp, "payment_collected": True}, format="json")
        self.assertEqual(r.data["status"], "completed", r.data)
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).status, "recovered")
        comp = (fee * 80 / 100).quantize(Decimal("0.01"))
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), comp)
        self.assertEqual(wallet_sum(self.quickfix, "dues_collected"), -fee)  # partner holds that cash

    def test_fee_payment_after_job_started_is_refunded(self):
        bid = self.book_direct(self.quickfix)
        self.dispatch(bid, "9000000002")
        pay = self.cust.post("/api/v1/payments/initiate/", {"purpose": "cancel_fee", "booking_id": bid, "reason": "x"},
                             format="json").data
        Booking.objects.filter(pk=bid).update(status="in_progress")  # job started before the payment completed
        self.cust.post("/api/v1/payments/verify/", {"payment_id": pay["payment_id"]}, format="json")
        b = Booking.objects.get(pk=bid)
        self.assertEqual(b.status, "in_progress")
        self.assertEqual(b.payments.get(purpose="cancel_fee").refunds.get().amount, Decimal(str(pay["amount"])))

    def test_arrived_online_cancel_keeps_fee_refunds_rest_and_credits_partner(self):
        bid = self.book_direct(self.quickfix, mode="online", qty=2)
        paid = Booking.objects.get(pk=bid).amount_paid
        self.dispatch(bid, "9000000002", upto="arrived")
        fee = self.expected_fee(bid, 40)
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Changed mind"}, format="json")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), fee)
        b = Booking.objects.get(pk=bid)
        self.assertEqual(b.payments.get().refunds.get().amount, paid - fee)
        self.assertFalse(CustomerDue.objects.filter(source_booking=b).exists())
        self.assertEqual(wallet_sum(self.quickfix, "cancel_compensation"), (fee * 80 / 100).quantize(Decimal("0.01")))

    def test_professional_late_means_free_cancel(self):
        bid = self.book_direct(self.quickfix)
        self.dispatch(bid, "9000000002")
        Booking.objects.filter(pk=bid).update(scheduled_start=timezone.now() - timedelta(minutes=31),
                                              scheduled_end=timezone.now() + timedelta(minutes=29))
        r = self.cust.post(f"/api/v1/bookings/{bid}/cancel/", {"reason": "Pro is late"}, format="json")
        self.assertEqual(Decimal(r.data["cancellation_fee"]), 0)
        self.assertFalse(CustomerDue.objects.exists())

    def test_fee_is_capped(self):
        AppSetting.objects.create(key="late_cancel_fee_cap", value=50)
        bid = self.book_direct(self.quickfix, qty=5)
        self.dispatch(bid, "9000000002", upto="arrived")
        b = self.cancel_paying(bid, "x")
        self.assertEqual(Decimal(b["cancellation_fee"]), Decimal("50.00"))

    def test_no_show_charges_arrived_fee(self):
        bid = self.book_direct(self.quickfix, qty=2)
        pro = self.dispatch(bid, "9000000002", upto="arrived")
        fee = self.expected_fee(bid, 40)
        r = pro.post(f"/api/v1/bookings/{bid}/no-show/")
        self.assertEqual(r.data["status"], "no_show", r.data)
        self.assertEqual(Decimal(r.data["cancellation_fee"]), fee)
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).amount, fee)

    def test_partner_cancel_charges_customer_nothing(self):
        bid = self.book_direct(self.quickfix, mode="online")
        paid = Booking.objects.get(pk=bid).amount_paid
        self.dispatch(bid, "9000000002")
        b = Booking.objects.get(pk=bid)
        from apps.bookings import services as svc
        svc.cancel(b, self.quickfix.owner, "partner", "Emergency")
        b.refresh_from_db()
        self.assertEqual(b.cancellation_fee, 0)
        self.assertEqual(b.payments.get().refunds.get().amount, paid)

    def test_freed_slot_is_backfilled_and_customer_gets_half_fee_back(self):
        # P has one carpenter, Q is a second carpenter partner a little further away
        p = make_live_partner("9222200001", "Solo Carpentry", 28.6260, 77.2190, service_names=("Carpenter",))
        q = make_live_partner("9222200002", "Other Carpentry", 28.6400, 77.2250, service_names=("Carpenter",))
        make_live_partner("9222200003", "Third Carpentry", 28.6450, 77.2300, service_names=("Carpenter",))
        bid = self.book_direct(p, service_name="Carpenter")
        self.dispatch(bid, "9222200001")

        # another customer's broadcast job at the same time: P is busy, so only Q gets it
        other = User.objects.create_user(phone="9333300001", user_type="customer", first_name="Other")
        Address.objects.create(user=other, label="Home", line1="5 Janpath", city="New Delhi", state="Delhi",
                               pincode="110001", latitude=Decimal("28.6255"), longitude=Decimal("77.2185"), is_default=True)
        oc = login("9333300001")
        oaddr = oc.get("/api/v1/addresses/").data[0]["id"]
        carp = Service.objects.get(name="Carpenter")
        item = q.rate_card.filter(service_item__service=carp).first().service_item_id
        r = oc.post("/api/v1/bookings/", {"notes": NOTE, "service_id": carp.id,
                                          "partner_id": q.id, "address_id": oaddr, "items": [{"service_item": item}],
                                          "scheduled_start": self.slot(), "payment_mode": "cash"}, format="json")
        job = r.data["id"]
        login("9222200002").post(f"/api/v1/bookings/{job}/reject/", {"reason": "Busy"}, format="json")
        self.assertEqual(Booking.objects.get(pk=job).status, "searching")
        self.assertFalse(BookingOffer.objects.filter(booking_id=job, partner=p).exists())

        # customer cancels late -> P's professional is free -> P gets the open job
        fee = Decimal(self.cancel_paying(bid, "Not needed")["cancellation_fee"])
        self.assertGreater(fee, 0)
        offer = BookingOffer.objects.get(booking_id=job, partner=p)
        self.assertEqual(offer.backfill_for_id, bid)

        r = login("9222200001").post(f"/api/v1/partner/job-requests/{offer.id}/accept/")
        self.assertEqual(r.data["status"], "confirmed", r.data)
        cancelled = Booking.objects.get(pk=bid)
        half = (fee / 2).quantize(Decimal("0.01"))
        self.assertEqual(cancelled.fee_refunded, half)
        self.assertEqual(cancelled.payments.get(purpose="cancel_fee").refunds.get().amount, half)
        self.assertEqual(wallet_sum(p, "cancel_compensation") + wallet_sum(p, "cancel_compensation_adjust"),
                         ((fee - half) * 80 / 100).quantize(Decimal("0.01")))

    def test_cancelling_a_booking_that_carries_dues_reopens_them(self):
        bid = self.book_direct(self.quickfix)
        pro = self.dispatch(bid, "9000000002", upto="arrived")
        pro.post(f"/api/v1/bookings/{bid}/no-show/")
        nid = self.book_direct(self.quickfix, service_name="Electrician")
        self.assertEqual(CustomerDue.objects.get(source_booking_id=bid).status, "added")
        self.cancel_paying(nid, "y")
        due = CustomerDue.objects.get(source_booking_id=bid)
        self.assertEqual((due.status, due.recovered_in_id), ("open", None))


@override_settings(OTP_DEBUG=True, PAYMENT_GATEWAY="mock", RAZORPAY_WEBHOOK_SECRET="whsec")
class UpiQrTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)
        AppSetting.objects.create(key="early_start_hours", value=72)

    def test_qr_for_cancel_fee_and_webhook_cancels_booking(self):
        import hashlib
        import hmac
        import json

        cust = login("9000000005")
        quickfix = AreaPartner.objects.get(display_name="QuickFix Home Services")
        t = (timezone.localtime() + timedelta(days=1)).replace(hour=11, minute=0, second=0, microsecond=0)
        svc = Service.objects.get(name="Plumber")
        item = quickfix.rate_card.filter(service_item__service=svc).first().service_item_id
        addr = cust.get("/api/v1/addresses/").data[0]["id"]
        bid = cust.post("/api/v1/bookings/", {"notes": NOTE, "service_id": svc.id, "partner_id": quickfix.id, "address_id": addr,
                                              "items": [{"service_item": item}], "scheduled_start": t.isoformat(),
                                              "payment_mode": "cash"}, format="json").data["id"]
        partner = login("9000000002")
        partner.post(f"/api/v1/bookings/{bid}/accept/")
        cw = Coworker.objects.filter(partner=quickfix, skills=svc).first()
        partner.post(f"/api/v1/bookings/{bid}/assign/", {"coworker_ids": [cw.id]}, format="json")
        login(cw.phone).post(f"/api/v1/bookings/{bid}/on-the-way/")

        pay = cust.post("/api/v1/payments/initiate/", {"purpose": "cancel_fee", "booking_id": bid, "reason": "Busy"},
                        format="json").data
        qr = cust.post(f"/api/v1/payments/{pay['payment_id']}/qr/").data
        self.assertTrue(qr["upi_string"].startswith("upi://pay?"))
        self.assertIn(f"am={pay['amount']}", qr["upi_string"])
        self.assertEqual(cust.get(f"/api/v1/payments/{pay['payment_id']}/").data["status"], "created")

        event = {"event": "qr_code.credited", "payload": {
            "qr_code": {"entity": {"id": qr["qr_id"], "notes": {"payment_id": str(pay["payment_id"])}}},
            "payment": {"entity": {"id": "pay_qr_1", "amount": int(Decimal(str(pay["amount"])) * 100)}}}}
        body = json.dumps(event).encode()
        sig = hmac.new(b"whsec", body, hashlib.sha256).hexdigest()
        r = self.client.post("/api/v1/payments/webhook/razorpay/", body, content_type="application/json",
                             HTTP_X_RAZORPAY_SIGNATURE=sig)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(cust.get(f"/api/v1/payments/{pay['payment_id']}/").data["status"], "success")
        b = Booking.objects.get(pk=bid)
        self.assertEqual((b.status, b.cancel_reason), ("cancelled", "Busy"))
