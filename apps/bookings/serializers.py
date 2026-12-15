from rest_framework import serializers

from apps.catalogue.models import BOOKING_TYPES

from .models import Booking, BookingItem, BookingStatusHistory


class ItemInputSerializer(serializers.Serializer):
    service_item = serializers.IntegerField()
    quantity = serializers.IntegerField(min_value=1, default=1)


class PricePreviewSerializer(serializers.Serializer):
    service_id = serializers.IntegerField()
    partner_id = serializers.IntegerField(required=False, allow_null=True,
                                          help_text="Required: prices come from the chosen partner's rate card")
    items = ItemInputSerializer(many=True, required=False, default=list,
                                help_text="Empty = book a visit only (partner's visit charge, work priced on site)")
    coupon_code = serializers.CharField(required=False, allow_blank=True, default="")
    bring_supplies = serializers.BooleanField(required=False, default=False)


class BookingCreateSerializer(PricePreviewSerializer):
    partner_id = serializers.IntegerField(required=False)
    address_id = serializers.IntegerField()
    notes = serializers.CharField(min_length=20, max_length=2000, error_messages={
        "required": "Describe the work you need (at least 20 characters).",
        "blank": "Describe the work you need (at least 20 characters).",
        "min_length": "Describe the work in a little more detail (at least 20 characters)."})
    scheduled_start = serializers.DateTimeField()
    booking_type = serializers.ChoiceField(choices=[c for c, _ in BOOKING_TYPES], default="scheduled")
    payment_mode = serializers.ChoiceField(choices=["online", "cash"], default="cash")
    answers = serializers.DictField(required=False, default=dict)


class BookingItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = BookingItem
        fields = ["id", "service_item", "name", "quantity", "unit_price", "total", "is_addon", "is_material", "addon_status"]


class HistorySerializer(serializers.ModelSerializer):
    actor_name = serializers.CharField(source="actor.full_name", read_only=True, default="System")

    class Meta:
        model = BookingStatusHistory
        fields = ["from_status", "to_status", "actor_name", "note", "created_at"]


class BookingSerializer(serializers.ModelSerializer):
    """Role-aware: customers see OTPs, coworkers see masked phone, partners see full details."""

    items = BookingItemSerializer(many=True, read_only=True)
    service_name = serializers.CharField(source="service.name", read_only=True)
    partner_name = serializers.CharField(source="partner.display_name", read_only=True, default=None)
    partner_rating = serializers.DecimalField(source="partner.rating_avg", max_digits=3, decimal_places=2, read_only=True,
                                              default=None)
    searching = serializers.SerializerMethodField()
    tip_paid = serializers.SerializerMethodField()
    supplies_list = serializers.SerializerMethodField()
    customer_name = serializers.CharField(source="customer.full_name", read_only=True)
    customer_phone = serializers.SerializerMethodField()
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    coworkers = serializers.SerializerMethodField()
    history = HistorySerializer(many=True, read_only=True)
    has_review = serializers.SerializerMethodField()
    with_actions = True  # detail view adds reschedule / rework / invoice info

    class Meta:
        model = Booking
        exclude = ["rejected_partner_ids"]

    def _role(self):
        req = self.context.get("request")
        return getattr(getattr(req, "user", None), "user_type", None)

    def get_customer_phone(self, obj):
        role = self._role()
        if role == "coworker":
            return "XXXXXX" + obj.customer.phone[-4:]
        return obj.customer.phone

    def get_coworkers(self, obj):
        return [{"id": c.id, "name": c.name, "phone": c.phone if self._role() != "customer" else None,
                 "rating": c.rating_avg, "photo": c.photo.url if c.photo else None} for c in obj.active_coworkers]

    def get_supplies_list(self, obj):
        return obj.service.supplies_list if obj.bring_supplies else []

    def get_tip_paid(self, obj):
        t = obj.tips.filter(status="paid").first()
        return t.amount if t else None

    def get_searching(self, obj):
        if obj.status != "searching":
            return None
        return {"round": obj.broadcast_round, "partners_notified": obj.offers.count(),
                "round_ends_at": obj.sla_due_at}

    def get_has_review(self, obj):
        return hasattr(obj, "review")

    def to_representation(self, obj):
        from .services import NO_PRO_REASON, booking_visit_due
        data = super().to_representation(obj)
        role = self._role()
        if role != "customer":
            data.pop("start_otp", None)
            data.pop("end_otp", None)
        data["visit_charge_due"] = booking_visit_due(obj)
        # Customer 2: a booking nobody could take is shown as "no professional available", not a plain cancellation
        data["no_pro_available"] = obj.status == "cancelled" and obj.cancelled_by == "system" and \
            (obj.cancel_reason or "").startswith(NO_PRO_REASON)
        if data["no_pro_available"]:
            data["status_label"] = "No professional available"
        if role == "admin":
            data["platform_earning"] = platform_earning(obj)
        data["parent_booking_no"] = obj.parent_booking.booking_no if obj.parent_booking_id else None
        if self.with_actions:
            from .services import reschedule_info, rework_info
            data["reworks"] = [{"id": r.id, "booking_no": r.booking_no, "status": r.status} for r in obj.reworks.all()]
            data["invoice_available"] = obj.status == "completed"
            if role == "customer":
                data["reschedule"] = reschedule_info(obj)
                data["rework"] = rework_info(obj)
        return data


def platform_earning(b):
    """Admin 2: what the platform earns from a booking (commission + GST on it + convenience fee + its tax)."""
    from decimal import Decimal

    from apps.core.config_defaults import get_setting
    fee = b.convenience_fee + b.tax
    ledger = getattr(b, "commission", None)
    if ledger:
        return {"commission": ledger.commission_amount, "gst_on_commission": ledger.gst_on_commission,
                "convenience_fee": fee, "total": ledger.commission_amount + ledger.gst_on_commission + fee, "final": True}
    if b.status in ("cancelled", "no_show"):
        kept = b.cancellation_fee - b.compensation_amount - b.fee_refunded
        return {"commission": Decimal("0"), "gst_on_commission": Decimal("0"), "convenience_fee": Decimal("0"),
                "cancellation_share": max(kept, Decimal("0")), "total": max(kept, Decimal("0")), "final": True}
    from .services import booking_visit_due
    value = b.subtotal + booking_visit_due(b) + b.addons_total - b.partner_discount_share
    pct = Decimal(str(get_setting("default_commission_percent")))
    try:
        from apps.payments.services import commission_percent
        pct = commission_percent(b)
    except Exception:
        pass
    commission = (value * pct / 100).quantize(Decimal("0.01"))
    gst = (commission * Decimal(str(get_setting("gst_percent"))) / 100).quantize(Decimal("0.01"))
    return {"commission": commission, "gst_on_commission": gst, "convenience_fee": fee,
            "total": commission + gst + fee, "final": False}


class BookingListSerializer(BookingSerializer):
    with_actions = False

    class Meta(BookingSerializer.Meta):
        exclude = ["rejected_partner_ids", "answers"]


class JobRequestSerializer(serializers.ModelSerializer):
    bring_supplies = serializers.BooleanField(source="booking.bring_supplies", read_only=True)
    supplies_list = serializers.SerializerMethodField()

    def get_supplies_list(self, obj):
        return obj.booking.service.supplies_list if obj.booking.bring_supplies else []

    """What a partner sees for a broadcast offer: enough to decide, no exact address or phone (privacy)."""

    booking_id = serializers.IntegerField(source="booking.id", read_only=True)
    booking_no = serializers.CharField(source="booking.booking_no", read_only=True)
    service_name = serializers.CharField(source="booking.service.name", read_only=True)
    scheduled_start = serializers.DateTimeField(source="booking.scheduled_start", read_only=True)
    scheduled_end = serializers.DateTimeField(source="booking.scheduled_end", read_only=True)
    area = serializers.SerializerMethodField()
    items = serializers.SerializerMethodField()
    payment_mode = serializers.CharField(source="booking.payment_mode", read_only=True)
    job_value = serializers.SerializerMethodField()
    notes = serializers.CharField(source="booking.notes", read_only=True)

    class Meta:
        from .models import BookingOffer
        model = BookingOffer
        fields = ["id", "booking_id", "booking_no", "service_name", "scheduled_start", "scheduled_end", "area", "items",
                  "bring_supplies", "supplies_list",
                  "payment_mode", "job_value", "notes", "distance_km", "round", "status", "expires_at", "created_at"]

    def get_area(self, obj):
        a = obj.booking.address
        return ", ".join(x for x in [a.get("line2"), a.get("city"), a.get("pincode")] if x)

    def get_items(self, obj):
        return [{"name": i.name, "quantity": i.quantity, "total": i.total} for i in obj.booking.items.all()]

    def get_job_value(self, obj):
        from .services import booking_visit_due
        b = obj.booking
        return b.subtotal + booking_visit_due(b) + b.supplies_charge - b.partner_discount_share
