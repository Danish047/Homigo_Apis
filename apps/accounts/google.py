"""Sign in with Google: verify the ID token from Google Identity Services, carry the profile
through the mobile-OTP step (signed, short-lived), and copy the Google profile photo."""
import logging

from django.conf import settings
from django.core import signing
from django.core.files.base import ContentFile

from apps.core.exceptions import BusinessError

log = logging.getLogger(__name__)
SALT = "homigo.google-link"
LINK_MAX_AGE = 15 * 60  # seconds the customer has to finish the mobile OTP step


def verify_credential(credential):
    """Return the verified Google profile, or raise BusinessError."""
    if not settings.GOOGLE_CLIENT_ID:
        raise BusinessError("GOOGLE_NOT_CONFIGURED", "Google sign-in is not available right now.", 503)
    from google.auth.transport import requests as google_requests
    from google.oauth2 import id_token

    try:
        info = id_token.verify_oauth2_token(credential, google_requests.Request(), settings.GOOGLE_CLIENT_ID)
    except ValueError:
        raise BusinessError("GOOGLE_TOKEN_INVALID", "Google sign-in failed. Please try again.", 400)
    if info.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise BusinessError("GOOGLE_TOKEN_INVALID", "Google sign-in failed. Please try again.", 400)
    return {
        "sub": info["sub"],
        "email": info.get("email", "") if info.get("email_verified") else "",
        "first_name": info.get("given_name", ""),
        "last_name": info.get("family_name", ""),
        "name": info.get("name", ""),
        "picture": info.get("picture", ""),
    }


def sign_profile(profile):
    return signing.dumps(profile, salt=SALT)


def load_profile(token):
    try:
        return signing.loads(token, salt=SALT, max_age=LINK_MAX_AGE)
    except signing.SignatureExpired:
        raise BusinessError("GOOGLE_LINK_EXPIRED", "Google sign-in timed out. Please tap Continue with Google again.")
    except signing.BadSignature:
        raise BusinessError("GOOGLE_TOKEN_INVALID", "Google sign-in failed. Please try again.")


def save_google_photo(user, picture_url):
    """Copy the Google photo into the user's avatar (only when they have none). Never fails the login."""
    if not picture_url or user.avatar:
        return
    import requests

    url = picture_url.replace("=s96-c", "=s256-c")
    try:
        r = requests.get(url, timeout=5)
        ctype = r.headers.get("Content-Type", "")
        if r.status_code == 200 and ctype.startswith("image/") and len(r.content) < 2_000_000:
            ext = "png" if "png" in ctype else "jpg"
            user.avatar.save(f"google_{user.pk}.{ext}", ContentFile(r.content), save=True)
    except requests.RequestException as e:  # network trouble: keep going without a photo
        log.warning("Google photo download failed for user %s: %s", user.pk, e)


def link_google(user, profile):
    """Attach a Google account to a phone-verified user and fill blanks from the Google profile."""
    from .models import User

    if user.user_type == "admin":
        raise BusinessError("GOOGLE_NOT_FOR_STAFF", "Staff accounts sign in with their password.", 403)
    if user.google_sub and user.google_sub != profile["sub"]:
        raise BusinessError("GOOGLE_ALREADY_LINKED", "This mobile number is already linked to another Google account.")
    if User.objects.filter(google_sub=profile["sub"]).exclude(pk=user.pk).exists():
        raise BusinessError("GOOGLE_IN_USE", "This Google account is already linked to another mobile number.")
    fields = []
    if not user.google_sub:
        user.google_sub = profile["sub"]
        fields.append("google_sub")
    if not user.email and profile.get("email"):
        user.email = profile["email"]
        fields.append("email")
    if not user.first_name and profile.get("first_name"):
        user.first_name, user.last_name = profile["first_name"], profile.get("last_name", "")
        fields += ["first_name", "last_name"]
    if fields:
        user.save(update_fields=fields)
    save_google_photo(user, profile.get("picture"))
