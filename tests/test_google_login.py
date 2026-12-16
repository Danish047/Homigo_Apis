"""Sign in with Google: first time needs the mobile OTP (links Google + copies the photo), next time logs straight in."""
import tempfile
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.accounts.models import User

PROFILE = {"sub": "g-123", "email": "asha@gmail.com", "first_name": "Asha", "last_name": "Rao", "name": "Asha Rao",
           "picture": "https://lh3.googleusercontent.com/a/x=s96-c"}


class FakeResp:
    status_code = 200
    headers = {"Content-Type": "image/jpeg"}
    content = b"\xff\xd8\xff" + b"0" * 100


@override_settings(OTP_DEBUG=True, GOOGLE_CLIENT_ID="test-client.apps.googleusercontent.com", MEDIA_ROOT=tempfile.mkdtemp())
@mock.patch("apps.accounts.views.verify_credential", return_value=dict(PROFILE))
@mock.patch("requests.get", return_value=FakeResp())
class GoogleLoginTests(TestCase):
    def setUp(self):
        cache.clear()

    def otp(self, phone):
        return self.client.post("/api/v1/auth/otp/send/", {"phone": phone}, format="json").json()["debug_otp"]

    def test_first_time_needs_phone_then_links_and_copies_photo(self, _get, _verify):
        r = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json").json()
        self.assertTrue(r["needs_phone"])
        self.assertEqual(r["profile"]["email"], "asha@gmail.com")
        v = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9833333333", "otp": self.otp("9833333333"),
                                                          "google_token": r["google_token"]}, content_type="application/json")
        self.assertEqual(v.status_code, 201, v.json())
        u = User.objects.get(phone="9833333333")
        self.assertEqual((u.google_sub, u.email, u.first_name), ("g-123", "asha@gmail.com", "Asha"))
        self.assertTrue(u.avatar.name.startswith("avatars/google_"))
        self.assertTrue(v.json()["user"]["avatar"].startswith("http"))
        self.assertTrue(v.json()["user"]["google_linked"])
        # next time: straight in
        again = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json")
        self.assertEqual(again.status_code, 200)
        self.assertIn("token", again.json())

    def test_existing_phone_user_gets_linked_and_keeps_name(self, _get, _verify):
        User.objects.create_user(phone="9844444444", first_name="Ravi")
        r = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json").json()
        v = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9844444444", "otp": self.otp("9844444444"),
                                                          "google_token": r["google_token"]}, content_type="application/json")
        self.assertEqual(v.status_code, 200)
        u = User.objects.get(phone="9844444444")
        self.assertEqual((u.google_sub, u.first_name), ("g-123", "Ravi"))

    def test_google_already_on_another_number_is_refused(self, _get, _verify):
        User.objects.create_user(phone="9855555555", google_sub="g-123")
        token = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json").json()
        self.assertIn("token", token)  # linked account logs in
        # a different number cannot take the same Google account
        from apps.accounts.google import sign_profile
        v = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9866666666", "otp": self.otp("9866666666"),
                                                          "google_token": sign_profile(dict(PROFILE))}, content_type="application/json")
        self.assertEqual(v.json()["code"], "GOOGLE_IN_USE")

    def test_staff_cannot_use_google(self, _get, _verify):
        User.objects.create_user(phone="9877777777", user_type="admin", google_sub="g-123")
        r = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json")
        self.assertEqual(r.json()["code"], "GOOGLE_NOT_FOR_STAFF")

    def test_tampered_token_is_refused(self, _get, _verify):
        v = self.client.post("/api/v1/auth/otp/verify/", {"phone": "9888888888", "otp": self.otp("9888888888"),
                                                          "google_token": "bad"}, content_type="application/json")
        self.assertEqual(v.json()["code"], "GOOGLE_TOKEN_INVALID")


class GoogleConfigTests(TestCase):
    @override_settings(GOOGLE_CLIENT_ID="")
    def test_off_without_client_id(self):
        self.assertEqual(self.client.get("/api/v1/auth/google/config/").json(), {"client_id": ""})
        r = self.client.post("/api/v1/auth/google/", {"credential": "x"}, content_type="application/json")
        self.assertEqual(r.status_code, 503)
