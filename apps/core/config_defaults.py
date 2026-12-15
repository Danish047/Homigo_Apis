"""Default values for admin-configurable settings (BRD section 18)."""
from decimal import Decimal

DEFAULTS = {
    "default_service_radius_km": 5,
    "fallback_radius_km": 8,
    "convenience_fee": 29,
    "gst_percent": 18,
    "default_commission_percent": 20,
    "acceptance_sla_minutes_instant": 10,
    "acceptance_sla_minutes_other": 60,
    "slot_minutes": 60,
    "working_hours_start": "08:00",
    "working_hours_end": "20:00",
    "free_cancel_hours": 4,
    "late_cancel_fee": 99,
    # Late cancel / no-show policy (customer pays only when the professional's time was really lost)
    "late_cancel_percent_on_the_way": 20,  # % of job value once the professional has left
    "late_cancel_percent_arrived": 40,  # % of job value after arrival, and for customer no-show
    "late_cancel_fee_cap": 500,  # upper limit for any customer cancellation fee
    "coworker_late_grace_minutes": 30,  # professional this late -> customer cancels free
    "cancel_compensation_percent": 80,  # share of a collected fee credited to the partner for the professional
    "backfill_refund_percent": 50,  # fee refunded to the customer when the freed slot gets a new job
    "reschedule_free_count": 2,  # customer can move a booking this many times
    "reschedule_min_hours": 2,  # ...and only when the slot is more than this many hours away
    "subscription_grace_days": 7,
    "cash_limit": 5000,
    "dispute_window_hours": 48,
    "review_window_days": 7,
    "min_coworkers_default": 1,
    "early_start_hours": 2,
    "broadcast_batch_size": 3,
    "broadcast_round_minutes": 5,
    "broadcast_max_rounds": 3,
    "tip_max_amount": 1000,
    "tip_window_days": 7,
    # Customer 4: support line shown in the app (Call support / SOS). A real IVR number can replace it later.
    "support_phone": "",
    "support_email": "",
    "support_whatsapp": "",
    # Company details shown on the website (About / Contact / policies) and on invoices
    "company_legal_name": "",
    "company_address": "",
    "company_gstin": "",
    "emergency_phone": "112",
}


def get_setting(key):
    from .models import AppSetting

    obj = AppSetting.objects.filter(key=key).first()
    value = obj.value if obj else DEFAULTS.get(key)
    if isinstance(value, float):
        return Decimal(str(value))
    return value
