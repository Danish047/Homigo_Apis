from django.db.models import Avg, Count, Q
from django.shortcuts import get_object_or_404
from rest_framework import mixins, permissions, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from apps.core.permissions import IsAdminOrReadOnly, IsPlatformAdmin

from .models import Service, ServiceCategory, ServiceItem, ServiceLead
from .serializers import (
    ServiceCategorySerializer, ServiceDetailSerializer, ServiceItemSerializer, ServiceLeadCreateSerializer,
    ServiceLeadSerializer, ServiceSerializer,
)


class LeadThrottle(SimpleRateThrottle):
    """'Notify me' limit per user / IP (rate in settings: DEFAULT_THROTTLE_RATES["lead"])."""

    scope = "lead"

    def get_cache_key(self, request, view):
        ident = request.user.pk if request.user and request.user.is_authenticated else self.get_ident(request)
        return self.cache_format % {"scope": self.scope, "ident": ident}


def short_name(u):
    """Privacy: first name + last initial only."""
    first, last = (u.first_name or "").strip(), (u.last_name or "").strip()
    if not first:
        return "Homigo customer"
    return f"{first} {last[0]}." if last else first


def is_admin(request):
    u = request.user
    return u.is_authenticated and (u.user_type == "admin" or u.is_superuser)


class CategoryViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = ServiceCategorySerializer
    pagination_class = None
    search_fields = ["name"]

    def get_queryset(self):
        qs = ServiceCategory.objects.all()
        return qs if is_admin(self.request) else qs.filter(is_active=True)


class ServiceViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminOrReadOnly]
    filterset_fields = ["category", "category__slug", "is_active"]

    def get_serializer_class(self):
        return ServiceDetailSerializer if self.action == "retrieve" else ServiceSerializer

    def get_queryset(self):
        qs = Service.objects.select_related("category").prefetch_related("items")
        if not is_admin(self.request):
            qs = qs.filter(is_active=True, category__is_active=True)
        q = self.request.query_params.get("q")
        if q:
            qs = qs.filter(Q(name__icontains=q) | Q(synonyms__icontains=q) | Q(category__name__icontains=q)
                           | Q(items__name__icontains=q)).distinct()
        return qs

    @action(detail=True, methods=["get"], permission_classes=[permissions.AllowAny])
    def reviews(self, request, pk=None):
        """GET /services/{id}/reviews/ -> rating summary + latest published reviews for this service (public)."""
        from apps.reviews.models import Review

        service = get_object_or_404(Service, pk=pk, is_active=True)
        qs = Review.objects.filter(booking__service=service, is_published=True, reported=False)
        summary = qs.aggregate(avg=Avg("rating_partner"), n=Count("id"))
        counts = {str(r["rating_partner"]): r["c"] for r in qs.values("rating_partner").annotate(c=Count("id"))}
        latest = qs.exclude(comment="").select_related("customer", "partner")[:10]
        return Response({
            "average": round(float(summary["avg"]), 1) if summary["avg"] else None,
            "count": summary["n"],
            "breakdown": {str(i): counts.get(str(i), 0) for i in range(5, 0, -1)},
            "reviews": [{
                "id": r.id, "rating": r.rating_partner, "comment": r.comment[:500], "tags": r.tags,
                "customer": short_name(r.customer), "partner": r.partner.display_name, "reply": r.reply,
                "created_at": r.created_at,
            } for r in latest],
        })

    @action(detail=True, methods=["post"], url_path="notify-me", permission_classes=[permissions.AllowAny],
            throttle_classes=[LeadThrottle])
    def notify_me(self, request, pk=None):
        """POST /services/{id}/notify-me/ -> save an unserved-area lead; we tell the customer when a partner goes live."""
        service = get_object_or_404(Service, pk=pk, is_active=True)
        s = ServiceLeadCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        user = request.user if request.user.is_authenticated else None
        lead, created = ServiceLead.objects.get_or_create(
            service=service, phone=d["phone"], pincode=d["pincode"], status=ServiceLead.Status.OPEN,
            defaults={"user": user, "name": d["name"] or (user.full_name if user else ""), "latitude": d["latitude"],
                      "longitude": d["longitude"], "area": d["area"]},
        )
        return Response({"id": lead.id, "created": created,
                         "message": "Thanks! We'll let you know as soon as this service is available in your area."},
                        status=201 if created else 200)


class AdminServiceLeadViewSet(mixins.ListModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    """Admin: unserved-area leads ('Notify me'), to plan where to onboard partners next."""

    permission_classes = [IsPlatformAdmin]
    serializer_class = ServiceLeadSerializer
    queryset = ServiceLead.objects.select_related("service")
    filterset_fields = ["service", "status", "pincode"]
    search_fields = ["phone", "area", "pincode", "name"]


class ServiceItemViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAdminOrReadOnly]
    serializer_class = ServiceItemSerializer
    filterset_fields = ["service", "pricing_model", "is_active"]
    pagination_class = None

    def get_queryset(self):
        qs = ServiceItem.objects.select_related("service")
        return qs if is_admin(self.request) else qs.filter(is_active=True)
