from rest_framework import serializers

from apps.accounts.serializers import validate_phone

from .models import BOOKING_TYPES, Service, ServiceCategory, ServiceItem, ServiceLead

BT_CODES = {c for c, _ in BOOKING_TYPES}


class ServiceItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = ServiceItem
        fields = "__all__"

    def validate(self, attrs):
        floor, ceil = attrs.get("price_floor"), attrs.get("price_ceiling")
        if floor and ceil and floor > ceil:
            raise serializers.ValidationError({"price_floor": "Floor cannot be more than ceiling."})
        return attrs


class ServiceSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True)
    category_icon = serializers.CharField(source="category.icon", read_only=True)
    starting_price = serializers.SerializerMethodField()

    class Meta:
        model = Service
        fields = "__all__"
        read_only_fields = ["slug"]

    def get_starting_price(self, obj):
        """Lowest price any verified partner charges for this service (admin no longer sets prices)."""
        from django.db.models import Min

        from apps.partners.models import RateCardItem
        return RateCardItem.objects.filter(
            service_item__service=obj, service_item__is_active=True, is_active=True,
            partner__verification_status="approved", partner__account_status="active",
        ).aggregate(v=Min("price"))["v"]

    def validate_booking_types(self, value):
        bad = set(value) - BT_CODES
        if bad:
            raise serializers.ValidationError(f"Unknown booking types: {', '.join(bad)}")
        return value


class ServiceDetailSerializer(ServiceSerializer):
    items = serializers.SerializerMethodField()

    def get_items(self, obj):
        return ServiceItemSerializer(obj.items.filter(is_active=True), many=True).data


class ServiceCategorySerializer(serializers.ModelSerializer):
    service_count = serializers.SerializerMethodField()

    class Meta:
        model = ServiceCategory
        fields = "__all__"
        read_only_fields = ["slug"]

    def get_service_count(self, obj):
        return obj.services.filter(is_active=True).count()


class ServiceLeadCreateSerializer(serializers.Serializer):
    phone = serializers.CharField()
    name = serializers.CharField(max_length=100, required=False, allow_blank=True, default="")
    latitude = serializers.DecimalField(max_digits=9, decimal_places=6)
    longitude = serializers.DecimalField(max_digits=9, decimal_places=6)
    area = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    pincode = serializers.CharField(max_length=10, required=False, allow_blank=True, default="")

    def validate_phone(self, value):
        return validate_phone(value)


class ServiceLeadSerializer(serializers.ModelSerializer):
    service_name = serializers.CharField(source="service.name", read_only=True)

    class Meta:
        model = ServiceLead
        fields = "__all__"
        read_only_fields = ["service", "user", "phone", "name", "latitude", "longitude", "area", "pincode", "created_at"]
