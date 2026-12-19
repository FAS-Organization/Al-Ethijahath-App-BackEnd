from django.contrib.auth import get_user_model
from rest_framework.exceptions import AuthenticationFailed
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.utils import get_md5_hash_password
from rest_framework_simplejwt.views import TokenRefreshView
from .authentication import check_portal_session


class RefreshSerializer(TokenRefreshSerializer):
    def validate(self, attrs):
        token = self.token_class(attrs["refresh"])
        user = get_user_model().objects.filter(pk=token.get("user_id")).first()
        if not user:
            raise AuthenticationFailed("Login unavailable.")
        check_portal_session(user, token)
        # Apply the same password-change check as access authentication before rotation.
        if (api_settings.CHECK_REVOKE_TOKEN
                and token.get(api_settings.REVOKE_TOKEN_CLAIM) != get_md5_hash_password(user.password)):
            raise AuthenticationFailed("Password changed. Sign in again.", code="password_changed")
        return super().validate(attrs)


class PortalRefreshView(TokenRefreshView):
    serializer_class = RefreshSerializer
