from django.contrib import admin

from .models import Service, ServiceCategory, ServiceItem, ServiceLead


class ItemInline(admin.TabularInline):
    model = ServiceItem
    extra = 0


@admin.register(Service)
class ServiceAdmin(admin.ModelAdmin):
    list_display = ("name", "category", "radius_km", "is_active")
    list_filter = ("category", "is_active")
    inlines = [ItemInline]


admin.site.register(ServiceCategory)


@admin.register(ServiceLead)
class ServiceLeadAdmin(admin.ModelAdmin):
    list_display = ("service", "area", "pincode", "phone", "status", "created_at")
    list_filter = ("status", "service")
    search_fields = ("phone", "area", "pincode")
