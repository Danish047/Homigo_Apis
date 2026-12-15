"""Booking domain logic: discovery, slots, pricing, state machine, cancellation and fallback."""
from datetime import datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.utils import timezone

from apps.catalogue.models import ServiceItem
from apps.core.config_defaults import get_setting
from apps.core.exceptions import BusinessError
from apps.core.utils import audit, bounding_box, haversine_km, random_otp
from apps.notifications.services import notify
from apps.partners.models import AreaPartner, Coworker, PartnerService

from .models import (
    OPEN_STATUSES, Booking, BookingAssignment, BookingItem, BookingOffer, BookingStatus, BookingStatusHistory, CustomerDue,
)

TWO = Decimal("0.01")
S = BookingStatus
NO_PRO_REASON = "No professional"  # system cancellations when nobody could take the job start with this


def money(v):
    return Decimal(v).quantize(TWO, ROUND_HALF_UP)


# ---------------- Discovery ----------------
def find_partners(service, lat, lng, exclude_ids=(), extra_radius_km=0, limit=10):
    """Nearest eligible partners for a service. Eligibility = BR-P1 go-live gate + within service radius."""
    max_r = float(get_setting("fallback_radius_km")) + 50
    lat_min, lat_max, lng_min, lng_max = bounding_box(lat, lng, max_r)
    candidates = (
        AreaPartner.objects.filter(
            partnerservice__service=service, partnerservice__is_active=True,
            verification_status="approved", account_status="active",
            latitude__range=(lat_min, lat_max), longitude__range=(lng_min, lng_max),
        ).exclude(id__in=list(exclude_ids)).select_related("bank_account")
    )
    results = []
    for p in candidates:
        d = haversine_km(lat, lng, p.latitude, p.longitude)
        if d > float(p.service_radius_km) + extra_radius_km:
            continue
        _, live = p.go_live_checklist(service)
        if live:
            results.append((p, round(d, 2)))
    results.sort(key=lambda r: (r[1], -float(r[0].rating_avg)))
    return results[:limit]


def eligible_coworkers(partner, service, start=None, end=None):
    qs = Coworker.objects.filter(partner=partner, verification_status="approved", status="active", skills=service)
    if start and end:
        busy = BookingAssignment.objects.filter(
            is_active=True, booking__status__in=OPEN_STATUSES,
            booking__scheduled_start__lt=end, booking__scheduled_end__gt=start,
        ).values_list("coworker_id", flat=True)
        qs = qs.exclude(id__in=busy)
    return qs


def slot_capacity(partner, service, start, end):
    capacity = Coworker.objects.filter(partner=partner, verification_status="approved", status="active", skills=service).count()
    booked = Booking.objects.filter(partner=partner, status__in=OPEN_STATUSES,
                                    scheduled_start__lt=end, scheduled_end__gt=start).count()
    return max(capacity - booked, 0)


def get_slots(partner, service, day, duration_minutes=60):
    tz = timezone.get_current_timezone()
    step = int(get_setting("slot_minutes"))
    start_dt = timezone.make_aware(datetime.combine(day, partner.working_hours_start or time(8)), tz)
    end_dt = timezone.make_aware(datetime.combine(day, partner.working_hours_end or time(20)), tz)
    earliest = timezone.now() + timedelta(hours=1)
    slots, cur = [], start_dt
    while cur + timedelta(minutes=duration_minutes) <= end_dt:
        slot_end = cur + timedelta(minutes=duration_minutes)
        past = cur < earliest
        free = 0 if past else slot_capacity(partner, service, cur, slot_end)
        # Customer 1: say why a slot is closed (past = less than 1 hour from now, full = no professional free)
        slots.append({"start": cur.isoformat(), "end": slot_end.isoformat(), "available": free > 0, "capacity": free,
                      "reason": "past" if past else ("" if free > 0 else "full")})
        cur += timedelta(minutes=step)
    return slots


def get_area_slots(service, lat, lng, day, duration_minutes=60):
    """Slots for a broadcast booking: a slot is open when any nearby live partner has capacity."""
    partners = [p for p, _ in find_partners(service, lat, lng, limit=5)]
    if not partners:
        return []
    merged = None
    for p in partners:
        slots = get_slots(p, service, day, duration_minutes)
        if merged is None:
            merged = {s["start"]: dict(s) for s in slots}
            continue
        for s in slots:
            m = merged.setdefault(s["start"], dict(s, capacity=0, available=False))
            m["capacity"] += s["capacity"]
            m["available"] = m["available"] or s["available"]
    return sorted(merged.values(), key=lambda s: s["start"])


# ---------------- Pricing ----------------
def partner_visit_charge(partner, service):
    ps = PartnerService.objects.filter(partner=partner, service=service, is_active=True).first()
    return money(ps.visit_charge if ps else 0)


def visit_due(visit_charge, work_total):
    """Visit charge is the minimum bill: adjusted against the work, charged in full only when no work is done."""
    return money(max(money(visit_charge) - money(work_total), Decimal("0")))


def booking_visit_due(booking):
    return visit_due(booking.visit_charge, booking.subtotal + booking.addons_total)


def price_items(partner, service, items):
    """items: [{'service_item': id, 'quantity': n}] -> priced lines from the chosen partner's own rate card."""
    if partner is None:
        raise BusinessError("PARTNER_REQUIRED", "Choose a provider to see prices.")
    lines = []
    rates = {r.service_item_id: r.price for r in partner.rate_card.filter(is_active=True, service_item__service=service)}
    for it in items:
        item = ServiceItem.objects.filter(pk=it["service_item"], service=service, is_active=True).first()
        if not item:
            raise BusinessError("INVALID_ITEM", "Selected item is not part of this service.")
        if item.id not in rates:
            raise BusinessError("ITEM_NOT_OFFERED", f"'{item.name}' is not offered by this provider.")
        qty = max(int(it.get("quantity", 1)), item.min_qty)
        price = rates[item.id]
        lines.append({"service_item": item, "name": item.name, "quantity": qty, "unit_price": price,
                      "total": money(price * qty), "duration": item.duration_minutes * qty})
    return lines


def supplies_for(service, requested=False):
    """Gap C13: returns (bring_kit, charge). 'included' always brings it; 'optional' only when the customer asks."""
    mode = service.supplies_mode
    bring = mode == "included" or (mode == "optional" and bool(requested))
    return bring, money(service.supplies_charge if bring else 0)


def build_quote(user, partner, service, items, coupon_code="", bring_supplies=False):
    from apps.offers.services import compute_discount

    lines = price_items(partner, service, items)
    subtotal = sum((l["total"] for l in lines), Decimal("0"))
    visit = partner_visit_charge(partner, service)
    if not lines and visit <= 0:
        raise BusinessError("NO_ITEMS", "Select at least one item.")
    visit_applied = visit_due(visit, subtotal)
    bring, supplies = supplies_for(service, bring_supplies)
    discount = partner_share = Decimal("0")
    offer = None
    if coupon_code:
        offer, discount, partner_share = compute_discount(coupon_code, user, service, partner, subtotal + visit_applied)
    fee = money(get_setting("convenience_fee"))
    tax = money(fee * Decimal(str(get_setting("gst_percent"))) / 100)  # GST on platform fee; service GST per CA advice
    dues = open_dues_total(user)
    total = money(subtotal + visit_applied + supplies - discount + fee + tax + dues)
    return {
        "lines": lines, "subtotal": money(subtotal), "visit_charge": visit, "visit_charge_due": visit_applied,
        "discount": money(discount),
        "bring_supplies": bring, "supplies_charge": supplies, "supplies_list": service.supplies_list if bring else [],
        "partner_discount_share": money(partner_share), "convenience_fee": fee, "tax": tax, "previous_dues": dues, "total": total,
        "duration_minutes": max(sum(l["duration"] for l in lines), 30 if lines else 60), "offer": offer,
    }


def open_dues_total(user):
    """Unpaid cancellation fees from earlier cash bookings; added to the next booking."""
    if not getattr(user, "is_authenticated", False):
        return Decimal("0")
    return money(sum((d.amount for d in CustomerDue.objects.filter(customer=user, status=CustomerDue.Status.OPEN)),
                     Decimal("0")))


# ---------------- State machine (BR-B1) ----------------
TRANSITIONS = {
    S.PAYMENT_PENDING: {S.PENDING_ACCEPTANCE, S.SEARCHING, S.CANCELLED},
    S.SEARCHING: {S.SEARCHING, S.CONFIRMED, S.CANCELLED},
    S.PENDING_ACCEPTANCE: {S.CONFIRMED, S.CANCELLED, S.PENDING_ACCEPTANCE, S.SEARCHING},
    S.CONFIRMED: {S.ASSIGNED, S.CANCELLED},
    S.ASSIGNED: {S.ASSIGNED, S.ON_THE_WAY, S.CANCELLED},
    S.ON_THE_WAY: {S.ARRIVED, S.CANCELLED},
    S.ARRIVED: {S.IN_PROGRESS, S.NO_SHOW, S.CANCELLED},
    S.IN_PROGRESS: {S.COMPLETION_REQUESTED},
    S.COMPLETION_REQUESTED: {S.COMPLETED, S.IN_PROGRESS},
    S.COMPLETED: {S.DISPUTED},
}


def transition(booking, to_status, actor=None, note=""):
    allowed = TRANSITIONS.get(booking.status, set())
    if to_status not in allowed:
        raise BusinessError("INVALID_STATUS_TRANSITION",
                            f"Cannot move booking from {booking.get_status_display()} to {S(to_status).label}.")
    BookingStatusHistory.objects.create(booking=booking, from_status=booking.status, to_status=to_status,
                                        actor=actor if getattr(actor, "is_authenticated", False) else None, note=note[:255])
    booking.status = to_status
    booking.save()
    return booking


def sla_minutes(booking):
    key = "acceptance_sla_minutes_instant" if booking.booking_type == "instant" else "acceptance_sla_minutes_other"
    return int(get_setting(key))


@transaction.atomic
def create_booking(user, service, partner, address, items, scheduled_start, booking_type, payment_mode,
                   notes="", answers=None, coupon_code="", distance_km=0, bring_supplies=False):
    """partner=None creates a broadcast booking (gap P1) that is offered to the nearest partners."""
    broadcast = partner is None
    quote = build_quote(user, partner, service, items, coupon_code, bring_supplies)
    end = scheduled_start + timedelta(minutes=quote["duration_minutes"])
    if scheduled_start < timezone.now() - timedelta(minutes=5):
        raise BusinessError("SLOT_IN_PAST", "Selected time is in the past.")
    if broadcast:
        candidates = broadcast_candidates(service, address.latitude, address.longitude, scheduled_start, end,
                                          payment_mode, exclude_ids=(), extra_radius_km=0)
        if not candidates:
            raise BusinessError("SLOT_UNAVAILABLE", "No professional is free at this time near you. Please pick another slot.", 409)
    else:
        # Lock partner row so two checkouts can't take the last slot at the same time.
        AreaPartner.objects.select_for_update().get(pk=partner.pk)
        if payment_mode == "cash" and not partner.accepts_cash:
            raise BusinessError("CASH_NOT_ALLOWED", "This provider accepts online payment only.")
        if booking_type != "instant" and slot_capacity(partner, service, scheduled_start, end) <= 0:
            raise BusinessError("SLOT_UNAVAILABLE", "This slot was just taken. Please pick another time.", 409)
    if payment_mode == "online":
        status = S.PAYMENT_PENDING
    else:
        status = S.SEARCHING if broadcast else S.PENDING_ACCEPTANCE
    booking = Booking.objects.create(
        customer=user, partner=partner, service=service, booking_type=booking_type,
        dispatch_mode=Booking.DispatchMode.BROADCAST if broadcast else Booking.DispatchMode.DIRECT,
        address=address.snapshot(), latitude=address.latitude, longitude=address.longitude, distance_km=distance_km,
        scheduled_start=scheduled_start, scheduled_end=end, notes=notes, answers=answers or {},
        status=status, payment_mode=payment_mode, subtotal=quote["subtotal"], visit_charge=quote["visit_charge"],
        discount=quote["discount"], partner_discount_share=quote["partner_discount_share"],
        convenience_fee=quote["convenience_fee"], tax=quote["tax"], previous_dues=quote["previous_dues"],
        total=quote["total"],
        bring_supplies=quote["bring_supplies"], supplies_charge=quote["supplies_charge"],
        coupon_code=quote["offer"].code if quote["offer"] else "", start_otp=random_otp(4), end_otp=random_otp(4),
    )
    for l in quote["lines"]:
        BookingItem.objects.create(booking=booking, service_item=l["service_item"], name=l["name"],
                                   quantity=l["quantity"], unit_price=l["unit_price"], total=l["total"])
    if quote["offer"]:
        from apps.offers.models import Redemption
        Redemption.objects.create(offer=quote["offer"], user=user, booking=booking, amount=quote["discount"])
        type(quote["offer"]).objects.filter(pk=quote["offer"].pk).update(used_count=quote["offer"].used_count + 1)
    if quote["previous_dues"] > 0:
        CustomerDue.objects.filter(customer=user, status=CustomerDue.Status.OPEN).update(
            status=CustomerDue.Status.ADDED, recovered_in=booking, updated_at=timezone.now())
    BookingStatusHistory.objects.create(booking=booking, to_status=status, actor=user, note="Booking created")
    if status == S.PENDING_ACCEPTANCE:
        send_to_partner(booking)
    elif status == S.SEARCHING:
        broadcast_next_round(booking)
    return booking


def send_to_partner(booking):
    booking.sla_due_at = timezone.now() + timedelta(minutes=sla_minutes(booking))
    booking.save(update_fields=["sla_due_at"])
    notify(booking.partner.owner, "booking_new", f"New booking {booking.booking_no}",
           f"{booking.service.name} on {timezone.localtime(booking.scheduled_start):%d %b, %I:%M %p}. Accept within SLA.",
           booking_id=booking.id)


def on_payment_success(booking):
    if booking.status != S.PAYMENT_PENDING:
        return
    if booking.dispatch_mode == Booking.DispatchMode.BROADCAST:
        transition(booking, S.SEARCHING, note="Payment received")
        broadcast_next_round(booking)
    else:
        transition(booking, S.PENDING_ACCEPTANCE, note="Payment received")
        send_to_partner(booking)


# ---------------- Broadcast dispatch (gap P1) ----------------
def broadcast_candidates(service, lat, lng, start, end, payment_mode, exclude_ids=(), extra_radius_km=0):
    """Nearest live partners who also have a free coworker for the slot (and take cash, if needed)."""
    out = []
    for p, dist in find_partners(service, lat, lng, exclude_ids=exclude_ids, extra_radius_km=extra_radius_km, limit=20):
        if payment_mode == "cash" and not p.accepts_cash:
            continue
        if slot_capacity(p, service, start, end) <= 0:
            continue
        out.append((p, dist))
    return out


def broadcast_next_round(booking, actor=None):
    """Send the booking to the next batch of nearest partners. Cancels with refund when nobody is left."""
    booking.offers.filter(status=BookingOffer.Status.PENDING).update(status=BookingOffer.Status.EXPIRED)
    max_rounds = int(get_setting("broadcast_max_rounds"))
    if booking.broadcast_round >= max_rounds:
        cancel(booking, actor, "system", "No professional accepted in time", waive_fee=True)
        return []
    already = set(booking.offers.values_list("partner_id", flat=True)) | set(booking.rejected_partner_ids)
    extra = 0
    if booking.broadcast_round >= 1:  # widen to the fallback radius after the first round
        extra = max(float(get_setting("fallback_radius_km")) - float(get_setting("default_service_radius_km")), 0)
    candidates = broadcast_candidates(booking.service, booking.latitude, booking.longitude, booking.scheduled_start,
                                      booking.scheduled_end, booking.payment_mode, exclude_ids=already,
                                      extra_radius_km=extra)[: int(get_setting("broadcast_batch_size"))]
    if not candidates:
        cancel(booking, actor, "system", "No professional available nearby", waive_fee=True)
        return []
    booking.broadcast_round += 1
    expires = timezone.now() + timedelta(minutes=int(get_setting("broadcast_round_minutes")))
    booking.sla_due_at = expires
    booking.save(update_fields=["broadcast_round", "sla_due_at"])
    offers = []
    for p, dist in candidates:
        offers.append(BookingOffer.objects.create(booking=booking, partner=p, round=booking.broadcast_round,
                                                  distance_km=dist, expires_at=expires))
        notify(p.owner, "job_request", f"New job request: {booking.service.name}",
               f"{timezone.localtime(booking.scheduled_start):%d %b, %I:%M %p} · {dist} km away · {booking.address.get('city')}. "
               "First partner to accept gets the job.", booking_id=booking.id)
    return offers


@transaction.atomic
def accept_offer(offer, actor):
    booking = Booking.objects.select_for_update().get(pk=offer.booking_id)
    offer = BookingOffer.objects.select_for_update().get(pk=offer.pk)
    if booking.status != S.SEARCHING or offer.status != BookingOffer.Status.PENDING:
        raise BusinessError("OFFER_NOT_AVAILABLE", "This job was already taken by another partner or has closed.", 409)
    if offer.expires_at < timezone.now():
        offer.status = BookingOffer.Status.EXPIRED
        offer.save(update_fields=["status"])
        raise BusinessError("OFFER_EXPIRED", "This job request has expired.", 410)
    if slot_capacity(offer.partner, booking.service, booking.scheduled_start, booking.scheduled_end) <= 0:
        raise BusinessError("SLOT_UNAVAILABLE", "You have no free professional for this time.", 409)
    now = timezone.now()
    offer.status, offer.responded_at = BookingOffer.Status.ACCEPTED, now
    offer.save(update_fields=["status", "responded_at"])
    booking.offers.filter(status=BookingOffer.Status.PENDING).exclude(pk=offer.pk).update(
        status=BookingOffer.Status.LOST, responded_at=now)
    booking.partner, booking.distance_km = offer.partner, offer.distance_km
    booking.save(update_fields=["partner", "distance_km"])
    accept(booking, actor)
    if offer.backfill_for_id:
        backfill_refund(offer.backfill_for, actor)
    return booking


@transaction.atomic
def decline_offer(offer, actor, reason=""):
    if offer.status != BookingOffer.Status.PENDING:
        raise BusinessError("OFFER_NOT_AVAILABLE", "This job request is no longer open.", 409)
    offer.status, offer.responded_at, offer.decline_reason = BookingOffer.Status.DECLINED, timezone.now(), reason[:255]
    offer.save(update_fields=["status", "responded_at", "decline_reason"])
    booking = Booking.objects.select_for_update().get(pk=offer.booking_id)
    if booking.status == S.SEARCHING and not booking.offers.filter(status=BookingOffer.Status.PENDING).exists():
        broadcast_next_round(booking, actor)


def accept(booking, actor):
    transition(booking, S.CONFIRMED, actor, f"Accepted by {booking.partner}")
    booking.accepted_at = timezone.now()
    booking.save(update_fields=["accepted_at"])
    notify(booking.customer, "booking_confirmed", "Booking confirmed",
           f"{booking.partner.display_name} accepted your booking {booking.booking_no}.", booking_id=booking.id)


@transaction.atomic
def reject_or_fallback(booking, actor, reason="", auto=False):
    """BR-B4: the chosen partner rejected / missed the SLA -> broadcast to the nearest other partners
    (gap P1) at the same price -> cancel + refund if nobody accepts."""
    if booking.status != S.PENDING_ACCEPTANCE:
        raise BusinessError("INVALID_STATUS_TRANSITION", "Only pending bookings can be rejected.")
    old_partner = booking.partner
    booking.rejected_partner_ids = list(set(booking.rejected_partner_ids) | {booking.partner_id})
    booking.partner, booking.dispatch_mode = None, Booking.DispatchMode.BROADCAST
    booking.fallback_count += 1
    booking.save()
    transition(booking, S.SEARCHING, actor, f"{old_partner} could not take it: {reason or 'not accepted'}")
    offers = broadcast_next_round(booking, actor)
    if offers:
        notify(booking.customer, "booking_reassigned", "Finding the best provider",
               f"{old_partner} is unavailable, so we sent booking {booking.booking_no} to other nearby professionals.",
               booking_id=booking.id)


def assign(booking, actor, coworker_ids):
    if booking.status not in (S.CONFIRMED, S.ASSIGNED):
        raise BusinessError("INVALID_STATUS_TRANSITION", "Accept the booking before assigning.")
    coworkers = list(Coworker.objects.filter(pk__in=coworker_ids, partner=booking.partner))
    if not coworkers or len(coworkers) != len(set(coworker_ids)):
        raise BusinessError("COWORKER_NOT_FOUND", "Coworker not found in your team.", 404)
    free_ids = set(eligible_coworkers(booking.partner, booking.service, booking.scheduled_start, booking.scheduled_end)
                   .values_list("id", flat=True))
    current = {a.coworker_id for a in booking.assignments.filter(is_active=True)}
    for c in coworkers:
        if not c.is_assignable or not c.skills.filter(pk=booking.service_id).exists():
            raise BusinessError("COWORKER_NOT_ELIGIBLE", f"{c.name} is not approved/active or lacks this skill.")
        if c.id not in free_ids and c.id not in current:
            raise BusinessError("COWORKER_BUSY", f"{c.name} already has a job at this time.", 409)
    booking.assignments.filter(is_active=True).update(is_active=False)
    for c in coworkers:
        BookingAssignment.objects.create(booking=booking, coworker=c, assigned_by=actor)
        notify(c.user, "job_assigned", "New job assigned",
               f"{booking.service.name} at {booking.address.get('city')} on {timezone.localtime(booking.scheduled_start):%d %b %I:%M %p}",
               booking_id=booking.id)
    transition(booking, S.ASSIGNED, actor, "Assigned: " + ", ".join(c.name for c in coworkers))
    notify(booking.customer, "coworker_assigned", "Professional assigned",
           f"{', '.join(c.name for c in coworkers)} will handle your booking {booking.booking_no}.", booking_id=booking.id)


def check_not_too_early(booking):
    """Field work can begin at most `early_start_hours` before the booked slot."""
    hours = float(get_setting("early_start_hours"))
    if booking.scheduled_start - timezone.now() > timedelta(hours=hours):
        when = timezone.localtime(booking.scheduled_start)
        raise BusinessError("TOO_EARLY", f"This job is scheduled for {when:%d %b, %I:%M %p}. You can start travel {hours:g} hours before.")


def check_otp(booking, entered, which):
    expected = booking.start_otp if which == "start" else booking.end_otp
    if str(entered).strip() != expected:
        raise BusinessError("INVALID_OTP", "OTP does not match. Ask the customer for the correct OTP.")


def recalc_total(booking):
    approved = booking.items.filter(is_addon=True, addon_status="approved")
    booking.addons_total = money(sum((i.total for i in approved), Decimal("0")))
    booking.total = money(booking.subtotal + booking_visit_due(booking) + booking.addons_total + booking.supplies_charge
                          - booking.discount + booking.convenience_fee + booking.tax + booking.previous_dues)
    booking.save(update_fields=["addons_total", "total"])


@transaction.atomic
def complete(booking, actor, otp=None, by_customer=False):
    if not by_customer:
        check_otp(booking, otp, "end")
    if booking.items.filter(addon_status="pending").exists():
        raise BusinessError("ADDON_PENDING", "Customer must approve or reject pending add-ons first.")
    if booking.status == S.IN_PROGRESS:
        transition(booking, S.COMPLETION_REQUESTED, actor, "Work finished")
    transition(booking, S.COMPLETED, actor, "Completed")
    booking.completed_at = timezone.now()
    booking.save(update_fields=["completed_at"])
    from apps.payments.services import post_completion
    post_completion(booking)
    partner = booking.partner
    partner.jobs_completed += 1
    partner.save(update_fields=["jobs_completed"])
    for c in booking.active_coworkers:
        c.jobs_completed += 1
        c.save(update_fields=["jobs_completed"])
    notify(booking.customer, "booking_completed", "Service completed",
           f"Booking {booking.booking_no} is complete. Please rate your experience.", booking_id=booking.id)


# ---------------- Late cancel / no-show policy ----------------
def job_value(booking):
    return money(booking.subtotal + booking_visit_due(booking) + booking.addons_total + booking.supplies_charge
                 - booking.discount)


def lost_time_fee(booking, percent_key):
    """Fee when the professional's time is lost: the visit charge or a % of the job value, whichever is
    higher, never above the cap."""
    base = money(booking.visit_charge or get_setting("late_cancel_fee"))
    pct = money(job_value(booking) * Decimal(str(get_setting(percent_key))) / 100)
    return min(max(base, pct), money(get_setting("late_cancel_fee_cap")))


def professional_is_late(booking, now=None):
    now = now or timezone.now()
    grace = timedelta(minutes=int(get_setting("coworker_late_grace_minutes")))
    return booking.status in (S.CONFIRMED, S.ASSIGNED, S.ON_THE_WAY) and now > booking.scheduled_start + grace


def cancellation_fee(booking, by):
    if by != "customer":
        return Decimal("0")
    if professional_is_late(booking):
        return Decimal("0")  # not the customer's fault
    if booking.status == S.ARRIVED:
        return lost_time_fee(booking, "late_cancel_percent_arrived")
    if booking.status == S.ON_THE_WAY:
        return lost_time_fee(booking, "late_cancel_percent_on_the_way")
    hours_left = (booking.scheduled_start - timezone.now()).total_seconds() / 3600
    if hours_left < float(get_setting("free_cancel_hours")) and booking.status not in (S.PAYMENT_PENDING, S.SEARCHING, S.PENDING_ACCEPTANCE):
        return min(money(get_setting("late_cancel_fee")), money(get_setting("late_cancel_fee_cap")))
    return Decimal("0")


def fee_to_pay_now(booking, fee):
    """Part of the cancellation fee not covered by what the customer already paid."""
    return max(money(fee) - money(booking.amount_paid), Decimal("0"))


@transaction.atomic
def cancel_after_fee_paid(booking, actor):
    """Called when a "cancel_fee" payment succeeds: cancel with the fee that was paid. If the booking can no
    longer be cancelled (e.g. the job already started), the fee payment is refunded."""
    from apps.payments.services import refund_booking

    booking = Booking.objects.select_for_update().get(pk=booking.pk)
    reason = booking.cancel_reason or "Cancelled by customer"
    if booking.status not in TRANSITIONS or S.CANCELLED not in TRANSITIONS[booking.status]:
        refund_booking(booking, booking.amount_paid, "Booking could not be cancelled any more", actor)
        return booking
    return cancel(booking, actor, "customer", reason, fee=money(booking.amount_paid))


def settle_customer_fee(booking, fee, reason, actor=None):
    """Keep the fee from what was paid and refund the rest. A fee that could not be taken (cash booking)
    becomes a due on the customer's next booking. The collected part is shared with the partner."""
    from apps.payments.services import credit_cancel_compensation, refund_booking

    fee = money(fee)
    booking.cancellation_fee = fee
    booking.save(update_fields=["cancellation_fee"])
    collected = min(fee, money(booking.amount_paid))
    if booking.amount_paid > collected:
        refund_booking(booking, booking.amount_paid - collected, reason, actor)
    if fee > collected:
        CustomerDue.objects.get_or_create(source_booking=booking,
                                          defaults={"customer": booking.customer, "amount": money(fee - collected)})
    credit_cancel_compensation(booking, collected)


def release_added_dues(booking):
    """A booking that carried earlier dues was cancelled: those dues wait for the next booking again."""
    CustomerDue.objects.filter(recovered_in=booking, status=CustomerDue.Status.ADDED).update(
        status=CustomerDue.Status.OPEN, recovered_in=None, updated_at=timezone.now())


def backfill_freed_slot(cancelled):
    """The professional of a late-cancelled booking is free again: offer nearby open (searching) jobs for
    the same time to that partner, so the slot can still earn."""
    partner = cancelled.partner
    if not partner or cancelled.scheduled_end <= timezone.now():
        return []
    service_ids = partner.services.filter(partnerservice__is_active=True).values_list("id", flat=True)
    jobs = (Booking.objects.filter(status=S.SEARCHING, service_id__in=list(service_ids),
                                   scheduled_start__lt=cancelled.scheduled_end, scheduled_end__gt=cancelled.scheduled_start)
            .exclude(offers__partner=partner).select_related("service")[:5])
    offers = []
    for job in jobs:
        match = [d for p, d in broadcast_candidates(job.service, job.latitude, job.longitude, job.scheduled_start,
                                                    job.scheduled_end, job.payment_mode) if p.pk == partner.pk]
        if not match:
            continue
        expires = job.sla_due_at or timezone.now() + timedelta(minutes=int(get_setting("broadcast_round_minutes")))
        offers.append(BookingOffer.objects.create(booking=job, partner=partner, round=job.broadcast_round or 1,
                                                  distance_km=match[0], expires_at=expires, backfill_for=cancelled))
        notify(partner.owner, "job_request", f"New job request: {job.service.name}",
               f"Your professional is free after {cancelled.booking_no} was cancelled. "
               f"{timezone.localtime(job.scheduled_start):%d %b, %I:%M %p} · {match[0]} km away. "
               "First partner to accept gets the job.", booking_id=job.id)
    return offers


def backfill_refund(cancelled, actor=None):
    """The freed slot got a new job, so the customer of the cancelled booking gets part of the fee back
    and the partner's compensation is reduced in the same ratio."""
    from apps.payments.services import refund_booking, wallet_post

    cancelled = Booking.objects.select_for_update().get(pk=cancelled.pk)
    fee = money(cancelled.cancellation_fee)
    if fee <= 0 or cancelled.fee_refunded > 0:
        return Decimal("0")
    part = money(fee * Decimal(str(get_setting("backfill_refund_percent"))) / 100)
    if part <= 0:
        return Decimal("0")
    due = CustomerDue.objects.filter(source_booking=cancelled).exclude(status=CustomerDue.Status.RECOVERED).first()
    if due:
        due.amount = money(max(due.amount - part, Decimal("0")))
        if due.amount <= 0:
            due.status = CustomerDue.Status.WAIVED
        due.save(update_fields=["amount", "status", "updated_at"])
        if due.recovered_in_id:
            target = due.recovered_in
            target.previous_dues = money(max(target.previous_dues - part, Decimal("0")))
            target.save(update_fields=["previous_dues"])
            recalc_total(target)
    else:
        refund_booking(cancelled, part, f"Slot of {cancelled.booking_no} was filled by another job", actor)
        if cancelled.compensation_amount > 0:
            claw = money(cancelled.compensation_amount * part / fee)
            wallet_post(cancelled.partner, -claw, "cancel_compensation_adjust",
                        f"Slot of {cancelled.booking_no} was filled by a new job", cancelled)
            cancelled.compensation_amount = money(cancelled.compensation_amount - claw)
    cancelled.fee_refunded = part
    cancelled.save(update_fields=["fee_refunded", "compensation_amount"])
    notify(cancelled.customer, "fee_refund", "Part of your cancellation fee is back",
           f"The professional's slot from {cancelled.booking_no} got another job, so ₹{part} of the fee is waived.",
           booking_id=cancelled.id)
    return part


@transaction.atomic
def no_show(booking, actor, note="Customer not available"):
    """Professional reached the address but the customer was not available."""
    transition(booking, S.NO_SHOW, actor, note)
    settle_customer_fee(booking, lost_time_fee(booking, "late_cancel_percent_arrived"), f"No-show: {note}", actor)
    release_added_dues(booking)
    backfill_freed_slot(booking)
    notify(booking.customer, "booking_no_show", "Marked as no-show",
           f"The professional could not meet you for {booking.booking_no}. Fee: ₹{booking.cancellation_fee}.",
           booking_id=booking.id)
    return booking


@transaction.atomic
def cancel(booking, actor, by, reason, waive_fee=False, fee=None):
    if fee is None:
        fee = Decimal("0") if waive_fee else cancellation_fee(booking, by)
    freed_slot = by == "customer" and booking.partner_id and booking.status not in (S.PAYMENT_PENDING, S.SEARCHING)
    transition(booking, S.CANCELLED, actor, f"Cancelled by {by}: {reason}")
    booking.cancelled_by, booking.cancel_reason = by, reason
    booking.save(update_fields=["cancelled_by", "cancel_reason"])
    settle_customer_fee(booking, fee, f"Cancellation: {reason}", actor)
    release_added_dues(booking)
    if by == "system" and reason.startswith(NO_PRO_REASON):
        notify(booking.customer, "no_pro_available", "No professional available right now",
               f"No professional is available for {booking.service.name} at the moment. Please try again in some time"
               f"{' — your payment will be refunded in full' if booking.amount_paid > 0 else ''}.", booking_id=booking.id)
    else:
        notify(booking.customer, "booking_cancelled", "Booking cancelled",
               f"Booking {booking.booking_no} was cancelled. {('Fee: ₹%s' % fee) if fee else ''}".strip(), booking_id=booking.id)
    booking.offers.filter(status=BookingOffer.Status.PENDING).update(status=BookingOffer.Status.EXPIRED)
    if by != "partner" and booking.partner_id:
        notify(booking.partner.owner, "booking_cancelled", "Booking cancelled", f"{booking.booking_no}: {reason}", booking_id=booking.id)
    for c in booking.active_coworkers:
        notify(c.user, "job_cancelled", "Job cancelled", f"{booking.booking_no} was cancelled.", booking_id=booking.id)
    if by == "admin":
        audit(actor, "booking_force_cancel", booking, reason=reason)
    if freed_slot:
        backfill_freed_slot(booking)
    return booking


# ---------------- Reschedule (BRD 9.7) ----------------
RESCHEDULABLE = (S.PENDING_ACCEPTANCE, S.CONFIRMED, S.ASSIGNED)


def reschedule_info(booking):
    """What the customer may do: allowed + reason, so the app can explain before they try."""
    limit = int(get_setting("reschedule_free_count"))
    min_hours = float(get_setting("reschedule_min_hours"))
    left = max(limit - booking.reschedule_count, 0)
    if booking.status not in RESCHEDULABLE or not booking.partner_id:
        return {"allowed": False, "left": left, "reason": "This booking can no longer be rescheduled."}
    if left <= 0:
        return {"allowed": False, "left": 0,
                "reason": f"You have already rescheduled this booking {limit} times. Cancel and book again instead."}
    if booking.scheduled_start - timezone.now() <= timedelta(hours=min_hours):
        return {"allowed": False, "left": left,
                "reason": f"Rescheduling closes {min_hours:g} hours before the slot. "
                          "You can still cancel as per the cancellation policy."}
    return {"allowed": True, "left": left, "reason": ""}


def free_capacity_excluding(booking, start, end):
    """slot_capacity() for this booking's partner, not counting the booking itself."""
    capacity = Coworker.objects.filter(partner=booking.partner, verification_status="approved", status="active",
                                       skills=booking.service).count()
    booked = (Booking.objects.filter(partner=booking.partner, status__in=OPEN_STATUSES,
                                     scheduled_start__lt=end, scheduled_end__gt=start)
              .exclude(pk=booking.pk).count())
    return max(capacity - booked, 0)


@transaction.atomic
def reschedule(booking, actor, new_start):
    info = reschedule_info(booking)
    if not info["allowed"]:
        raise BusinessError("RESCHEDULE_NOT_ALLOWED", info["reason"])
    if new_start < timezone.now() + timedelta(hours=1):
        raise BusinessError("SLOT_IN_PAST", "Pick a time at least 1 hour from now.")
    if new_start == booking.scheduled_start:
        raise BusinessError("SAME_SLOT", "This is already the booked time.")
    AreaPartner.objects.select_for_update().get(pk=booking.partner_id)
    duration = booking.scheduled_end - booking.scheduled_start
    new_end = new_start + duration
    if free_capacity_excluding(booking, new_start, new_end) <= 0:
        raise BusinessError("SLOT_UNAVAILABLE", "No professional is free at that time. Please pick another slot.", 409)
    old = timezone.localtime(booking.scheduled_start)
    booking.scheduled_start, booking.scheduled_end = new_start, new_end
    booking.reschedule_count += 1
    note = f"Rescheduled by customer from {old:%d %b %I:%M %p}"
    # An assigned professional who is busy at the new time is released; the partner assigns again.
    released = []
    for a in booking.assignments.filter(is_active=True).select_related("coworker"):
        busy = BookingAssignment.objects.filter(
            coworker=a.coworker, is_active=True, booking__status__in=OPEN_STATUSES,
            booking__scheduled_start__lt=new_end, booking__scheduled_end__gt=new_start,
        ).exclude(booking=booking).exists()
        if busy:
            a.is_active = False
            a.save(update_fields=["is_active"])
            released.append(a.coworker)
    from_status = booking.status
    if released and not booking.assignments.filter(is_active=True).exists():
        booking.status = S.CONFIRMED
    if booking.status == S.PENDING_ACCEPTANCE:
        booking.sla_due_at = timezone.now() + timedelta(minutes=sla_minutes(booking))
    booking.save()
    BookingStatusHistory.objects.create(booking=booking, from_status=from_status, to_status=booking.status,
                                        actor=actor, note=note[:255])
    when = timezone.localtime(new_start)
    msg = f"Booking {booking.booking_no} moved to {when:%d %b, %I:%M %p}."
    notify(booking.partner.owner, "booking_rescheduled", "Booking rescheduled",
           msg + (" Please assign a professional again." if released else ""), booking_id=booking.id)
    for a in booking.assignments.filter(is_active=True).select_related("coworker__user"):
        notify(a.coworker.user, "booking_rescheduled", "Job rescheduled", msg, booking_id=booking.id)
    for c in released:
        notify(c.user, "job_unassigned", "Job moved", f"{msg} It is no longer assigned to you.", booking_id=booking.id)
    audit(actor, "booking_reschedule", booking, **{"from": old.isoformat(), "to": when.isoformat()})
    return booking


# ---------------- Warranty / rework (BRD 14.3) ----------------
def warranty_until(booking):
    if booking.status != S.COMPLETED or not booking.completed_at:
        return None
    return booking.completed_at + timedelta(days=booking.service.warranty_days)


def rework_info(booking):
    until = warranty_until(booking)
    open_rework = booking.reworks.filter(status__in=OPEN_STATUSES).first()
    if booking.parent_booking_id:
        return {"allowed": False, "until": None, "open_rework": None, "reason": "This is already a rework booking."}
    if until is None or booking.service.warranty_days == 0:
        return {"allowed": False, "until": until, "open_rework": None, "reason": "No warranty on this booking."}
    if open_rework:
        return {"allowed": False, "until": until, "open_rework": open_rework.id,
                "reason": f"Rework {open_rework.booking_no} is already open for this job."}
    if timezone.now() > until:
        return {"allowed": False, "until": until, "open_rework": None,
                "reason": f"The warranty ended on {timezone.localtime(until):%d %b %Y}."}
    return {"allowed": True, "until": until, "open_rework": None, "reason": ""}


@transaction.atomic
def create_rework(booking, actor, issue, start):
    """A linked zero-value booking for the same partner; the partner accepts and assigns as usual
    (the previous professional is suggested)."""
    info = rework_info(booking)
    if not info["allowed"]:
        raise BusinessError("REWORK_NOT_ALLOWED", info["reason"])
    issue = (issue or "").strip()
    if len(issue) < 5:
        raise BusinessError("ISSUE_REQUIRED", "Tell us what is wrong (at least a few words).")
    if start < timezone.now() + timedelta(hours=1):
        raise BusinessError("SLOT_IN_PAST", "Pick a time at least 1 hour from now.")
    AreaPartner.objects.select_for_update().get(pk=booking.partner_id)
    end = start + (booking.scheduled_end - booking.scheduled_start)
    if slot_capacity(booking.partner, booking.service, start, end) <= 0:
        raise BusinessError("SLOT_UNAVAILABLE", "No professional is free at that time. Please pick another slot.", 409)
    rework = Booking.objects.create(
        customer=booking.customer, partner=booking.partner, service=booking.service, booking_type="rework",
        dispatch_mode=Booking.DispatchMode.DIRECT, address=booking.address, latitude=booking.latitude,
        longitude=booking.longitude, distance_km=booking.distance_km, scheduled_start=start, scheduled_end=end,
        notes=f"Free rework for {booking.booking_no}: {issue}"[:1000], status=S.PENDING_ACCEPTANCE,
        payment_mode=Booking.PaymentMode.CASH, parent_booking=booking, rework_reason=issue,
        start_otp=random_otp(4), end_otp=random_otp(4),
    )
    for i in booking.items.exclude(addon_status=BookingItem.AddonStatus.REJECTED):
        BookingItem.objects.create(booking=rework, service_item=i.service_item, name=f"Rework: {i.name}",
                                   quantity=i.quantity, unit_price=0, total=0)
    BookingStatusHistory.objects.create(booking=rework, to_status=rework.status, actor=actor,
                                        note=f"Warranty rework of {booking.booking_no}")
    previous = ", ".join(c.name for c in booking.active_coworkers)
    send_to_partner(rework)
    notify(booking.partner.owner, "rework_requested", f"Free rework requested · {booking.booking_no}",
           f"Customer reports: {issue[:120]}" + (f" Previous professional: {previous}." if previous else ""),
           booking_id=rework.id)
    audit(actor, "rework_create", rework, parent=booking.booking_no, issue=issue[:200])
    return rework
