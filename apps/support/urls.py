from django.urls import path
from rest_framework.routers import DefaultRouter

from .views import AdminContactMessageViewSet, PublicContactView, TicketViewSet

router = DefaultRouter()
router.register("tickets", TicketViewSet, basename="ticket")
router.register("admin/contact-messages", AdminContactMessageViewSet, basename="admin-contact-message")
urlpatterns = [path("public/contact/", PublicContactView.as_view())] + router.urls
