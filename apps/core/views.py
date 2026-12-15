import mimetypes

from django.core import signing
from django.http import FileResponse
from rest_framework import mixins, permissions, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from .config_defaults import DEFAULTS
from .models import AppSetting, AuditLog
from .permissions import IsPlatformAdmin
from .serializers import AppSettingSerializer, AuditLogSerializer


class HealthView(APIView):
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"status": "ok", "service": "homigo-api"})


class AppSettingViewSet(viewsets.ModelViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = AppSettingSerializer
    queryset = AppSetting.objects.all().order_by("key")
    pagination_class = None
    lookup_field = "key"

    def list(self, request, *args, **kwargs):
        stored = {s.key: s for s in self.get_queryset()}
        data = []
        for key, default in DEFAULTS.items():
            s = stored.get(key)
            data.append({"key": key, "value": s.value if s else default, "default": default,
                         "description": s.description if s else ""})
        return Response(data)

    def update(self, request, *args, **kwargs):
        key = kwargs["key"]
        obj, _ = AppSetting.objects.update_or_create(key=key, defaults={"value": request.data.get("value")})
        AuditLog.objects.create(actor=request.user, action="config_change", entity="AppSetting", entity_id=key,
                                data={"value": obj.value})
        return Response(AppSettingSerializer(obj).data)


class AuditLogViewSet(mixins.ListModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = AuditLogSerializer
    queryset = AuditLog.objects.select_related("actor").all()
    filterset_fields = ["action", "entity"]


class SupportContactView(APIView):
    """GET /public/support/ -> support contacts + company details (Contact / About / policy pages, Call support, SOS)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        from .config_defaults import get_setting
        keys = ["support_phone", "support_email", "support_whatsapp", "company_legal_name", "company_address", "company_gstin"]
        data = {k: get_setting(k) or "" for k in keys}
        data["emergency_phone"] = get_setting("emergency_phone") or "112"
        return Response(data)


class PublicPolicyView(APIView):
    """GET /public/policy/ -> the admin-set numbers the Cancellation & Refund page quotes, so the page never goes stale."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []
    KEYS = ["free_cancel_hours", "late_cancel_fee", "late_cancel_percent_on_the_way", "late_cancel_percent_arrived",
            "late_cancel_fee_cap", "coworker_late_grace_minutes", "backfill_refund_percent", "reschedule_free_count",
            "reschedule_min_hours", "convenience_fee", "tip_window_days", "review_window_days"]

    def get(self, request):
        from .config_defaults import get_setting
        return Response({k: get_setting(k) for k in self.KEYS})


class PublicStatsView(APIView):
    """Real platform numbers for the public website (cached 10 min)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        from django.core.cache import cache

        data = cache.get("public_stats")
        if data is None:
            from django.db.models import Avg, Count

            from apps.bookings.models import Booking, BookingStatus
            from apps.catalogue.models import Service
            from apps.partners.models import AreaPartner, Coworker, VerificationStatus
            from apps.reviews.models import Review

            partners = AreaPartner.objects.filter(
                verification_status=VerificationStatus.APPROVED, account_status=AreaPartner.AccountStatus.ACTIVE
            )
            reviews = Review.objects.filter(is_published=True).aggregate(avg=Avg("rating_partner"), n=Count("id"))
            data = {
                "bookings_completed": Booking.objects.filter(status=BookingStatus.COMPLETED).count(),
                "verified_partners": partners.count(),
                "verified_professionals": Coworker.objects.filter(
                    verification_status=VerificationStatus.APPROVED, status=Coworker.Status.ACTIVE
                ).count(),
                "cities": partners.values("city").distinct().count(),
                "services": Service.objects.filter(is_active=True).count(),
                "average_rating": round(float(reviews["avg"]), 1) if reviews["avg"] else None,
                "reviews_count": reviews["n"],
            }
            cache.set("public_stats", data, 600)
        return Response(data)


class PrivateFileView(APIView):
    """Serves a private file from local disk when the signed link is valid (USE_S3=false only)."""
    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request, token):
        from .exceptions import BusinessError
        from .storage import private_storage, read_token

        try:
            name = read_token(token)
        except signing.SignatureExpired:
            raise BusinessError("LINK_EXPIRED", "This document link has expired. Reload the page.", 403)
        except signing.BadSignature:
            raise BusinessError("INVALID_LINK", "Invalid document link.", 403)
        storage = private_storage()
        if not name.startswith("private/") or not storage.exists(name):
            raise BusinessError("NOT_FOUND", "Document not found.", 404)
        resp = FileResponse(storage.open(name, "rb"), content_type=mimetypes.guess_type(name)[0] or "application/octet-stream")
        resp["Content-Disposition"] = "inline"
        resp["Cache-Control"] = "private, no-store"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp
