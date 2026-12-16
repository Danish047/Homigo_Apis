from django.conf import settings
from django.contrib.auth import authenticate
from django.db import transaction
from django.utils import timezone
from knox.models import AuthToken
from rest_framework import generics, mixins, permissions, status, viewsets
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.core.exceptions import BusinessError
from apps.core.permissions import IsPlatformAdmin

from .models import Address, User
from .google import link_google, load_profile, save_google_photo, sign_profile, verify_credential
from .serializers import (
    AddressSerializer, AdminUserSerializer, AvatarSerializer, GoogleLoginSerializer, OTPSendSerializer,
    OTPVerifySerializer, PasswordLoginSerializer, UserSerializer,
)
from .services import check_otp, issue_otp


def token_response(user, created=False, request=None):
    token = AuthToken.objects.create(user)[1]
    return Response(
        {"token": token, "user": UserSerializer(user, context={"request": request}).data, "is_new_user": created},
        status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
    )


class OTPSendView(APIView):
    serializer_class = OTPSendSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp"

    def post(self, request):
        s = OTPSendSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        phone = s.validated_data["phone"]
        code = issue_otp(phone)
        data = {"message": "OTP sent", "is_registered": User.objects.filter(phone=phone).exists()}
        if settings.OTP_DEBUG:
            data["debug_otp"] = code  # local development only
        return Response(data)


class OTPVerifyView(APIView):
    serializer_class = OTPVerifySerializer
    permission_classes = [permissions.AllowAny]

    @transaction.atomic
    def post(self, request):
        s = OTPVerifySerializer(data=request.data)
        s.is_valid(raise_exception=True)
        d = s.validated_data
        google = load_profile(d["google_token"]) if d.get("google_token") else None
        check_otp(d["phone"], d["otp"])
        user = User.objects.filter(phone=d["phone"]).first()
        created = False
        if user is None:
            code = (d.get("referral_code") or "").strip()
            referrer = User.objects.filter(referral_code=code, is_active=True).first() if code else None
            if code and referrer is None:
                raise BusinessError("INVALID_REFERRAL", "This referral code is not valid. Check it or leave it empty.")
            first, last = d.get("first_name", ""), d.get("last_name", "")
            if google and not first:
                first, last = google.get("first_name", ""), google.get("last_name", "")
            user = User.objects.create_user(
                phone=d["phone"], user_type=d["user_type"],
                first_name=first, last_name=last,
                referred_by=referrer,
                whatsapp_opt_in=d.get("whatsapp_opt_in", False),
            )
            created = True
        if not user.is_active:
            raise BusinessError("ACCOUNT_DISABLED", "Your account is disabled.", 403)
        user.is_phone_verified = True
        fields = ["is_phone_verified"]
        # The login screen says "By continuing, you agree to the Terms and Privacy Policy" -> record when (DPDP)
        if user.terms_accepted_at is None:
            user.terms_accepted_at = timezone.now()
            fields.append("terms_accepted_at")
        user.save(update_fields=fields)
        if google:
            link_google(user, google)
        return token_response(user, created, request)


class GoogleConfigView(APIView):
    """GET /auth/google/config/ -> the public client ID (empty = Google sign-in switched off)."""

    permission_classes = [permissions.AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"client_id": settings.GOOGLE_CLIENT_ID})


class GoogleLoginView(APIView):
    """POST /auth/google/ {credential} -> logs in a user whose Google account is already linked.
    First time: returns needs_phone + google_token; the app then verifies the mobile by OTP and sends
    google_token with /auth/otp/verify/, which links Google and copies the profile photo."""

    serializer_class = GoogleLoginSerializer
    permission_classes = [permissions.AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "otp"

    def post(self, request):
        s = GoogleLoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        profile = verify_credential(s.validated_data["credential"])
        user = User.objects.filter(google_sub=profile["sub"]).first()
        if user:
            if not user.is_active:
                raise BusinessError("ACCOUNT_DISABLED", "Your account is disabled.", 403)
            if user.user_type == "admin":
                raise BusinessError("GOOGLE_NOT_FOR_STAFF", "Staff accounts sign in with their password.", 403)
            save_google_photo(user, profile.get("picture"))
            return token_response(user, False, request)
        return Response({
            "needs_phone": True,
            "google_token": sign_profile(profile),
            "profile": {"name": profile["name"], "email": profile["email"], "picture": profile["picture"]},
        })


class PasswordLoginView(APIView):
    """Password login for admin staff (customers/partners/coworkers use OTP)."""

    serializer_class = PasswordLoginSerializer

    permission_classes = [permissions.AllowAny]

    def post(self, request):
        s = PasswordLoginSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        user = authenticate(request, phone=s.validated_data["phone"], password=s.validated_data["password"])
        if not user:
            raise BusinessError("INVALID_CREDENTIALS", "Invalid phone or password.", 400)
        return token_response(user, False, request)


class LogoutView(APIView):
    def post(self, request):
        request._auth.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class MeView(generics.RetrieveUpdateAPIView):
    serializer_class = UserSerializer

    def get_object(self):
        return self.request.user


class DeleteAccountView(APIView):
    """POST /me/delete/ {"confirm": "DELETE"} -> customer erases their account (DPDP right to erasure).
    Personal details are removed; past bookings and invoices stay (tax records) without the name or phone."""

    @transaction.atomic
    def post(self, request):
        from apps.bookings.models import OPEN_STATUSES, CustomerDue

        u = request.user
        if u.user_type != "customer":
            raise BusinessError("CUSTOMER_ONLY", "Partner and staff accounts are closed through Homigo support.", 403)
        if request.data.get("confirm") != "DELETE":
            raise BusinessError("CONFIRM_REQUIRED", 'Type DELETE to confirm.')
        if u.bookings.filter(status__in=OPEN_STATUSES).exists():
            raise BusinessError("OPEN_BOOKINGS", "Finish or cancel your open bookings first.")
        if CustomerDue.objects.filter(customer=u, status__in=["open", "added"]).exists():
            raise BusinessError("OPEN_DUES", "Please clear your pending cancellation fee first.")
        u.addresses.all().delete()
        if u.avatar:
            u.avatar.delete(save=False)
        u.first_name, u.last_name, u.email = "Deleted", "user", ""
        u.phone = u.username = f"deleted{u.pk}"[:15]
        u.date_of_birth, u.gender = None, ""
        u.referral_code, u.whatsapp_opt_in, u.is_active = "", False, False
        u.deleted_at = timezone.now()
        u.set_unusable_password()
        u.save()
        AuthToken.objects.filter(user=u).delete()
        from apps.core.utils import audit
        audit(u, "account_delete", u)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AvatarView(generics.UpdateAPIView):
    serializer_class = AvatarSerializer
    parser_classes = [MultiPartParser, FormParser]

    def get_object(self):
        return self.request.user


class AddressViewSet(viewsets.ModelViewSet):
    serializer_class = AddressSerializer
    pagination_class = None

    def get_queryset(self):
        return Address.objects.filter(user=self.request.user)

    def perform_create(self, serializer):
        is_first = not Address.objects.filter(user=self.request.user).exists()
        addr = serializer.save(user=self.request.user, is_default=serializer.validated_data.get("is_default") or is_first)
        self._single_default(addr)

    def perform_update(self, serializer):
        self._single_default(serializer.save())

    def _single_default(self, addr):
        if addr.is_default:
            Address.objects.filter(user=addr.user).exclude(pk=addr.pk).update(is_default=False)


class AdminUserViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin,
                       mixins.CreateModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsPlatformAdmin]
    serializer_class = AdminUserSerializer
    queryset = User.objects.all().order_by("-date_joined")
    filterset_fields = ["user_type", "admin_role", "is_active"]
    search_fields = ["phone", "first_name", "last_name", "email"]

    def perform_create(self, serializer):
        data = dict(serializer.validated_data)
        password = data.pop("password", None) or None
        if data.get("user_type") == "admin":
            data["is_staff"] = True
        serializer.instance = User.objects.create_user(password=password, **data)
