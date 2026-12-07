import logging
from datetime import timedelta
from math import ceil

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from drf_spectacular.utils import OpenApiResponse, extend_schema, inline_serializer
from rest_framework import generics, serializers, status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.token_blacklist.models import BlacklistedToken, OutstandingToken
from rest_framework_simplejwt.tokens import RefreshToken

from .chatflow import ChatFlowError, chatflow_send_text
from .models import PasswordResetChallenge, User
from .otp import generate_otp
from .serializers import PasswordChangeSerializer, PasswordResetConfirmSerializer, RequestCodeSerializer

logger = logging.getLogger(__name__)

SEND_WINDOW = timedelta(hours=1)
MAX_SENDS_PER_WINDOW = 5
INVALID_CODE = "Неверный код или срок его действия истёк."


def _lock_eligible_user(**lookup) -> User | None:
    # Serialize requests for the same account across Django workers.
    user = (
        User.objects.select_for_update()
        .filter(is_verify=True, is_active=True, **lookup)
        .first()
    )
    if user and user.has_usable_password():
        return user
    return None


def _code_digest(user: User, code: str) -> str:
    return salted_hmac(
        "safa.password-reset", f"{user.pk}:{user.password}:{code}", algorithm="sha256"
    ).hexdigest()


@transaction.atomic
def _reserve_code(
    phone: str, cooldown: int, ttl: int
) -> tuple[PasswordResetChallenge, str] | None:
    user = _lock_eligible_user(phone_number=phone)
    if user is None:
        return None

    challenge, _ = PasswordResetChallenge.objects.get_or_create(user=user)
    now = timezone.now()
    if challenge.resend_at and now < challenge.resend_at:
        return None

    window_start = challenge.send_window_started_at
    if not window_start or now >= window_start + SEND_WINDOW:
        challenge.send_window_started_at = now
        challenge.sends_in_window = 0
    if challenge.sends_in_window >= MAX_SENDS_PER_WINDOW:
        return None

    code = generate_otp(length=6)
    challenge.code_digest = _code_digest(user, code)
    challenge.expires_at = now + timedelta(seconds=ttl)
    challenge.resend_at = now + timedelta(seconds=cooldown)
    challenge.attempts = 0
    challenge.sends_in_window += 1
    challenge.save()
    return challenge, code


class PasswordResetRequestThrottle(AnonRateThrottle):
    scope = "password_reset_request"
    rate = "20/hour"


@extend_schema(
    tags=["Аутентификация"],
    responses={
        202: inline_serializer(
            "PasswordResetRequestAccepted",
            fields={"retry_after": serializers.IntegerField()},
        ),
        429: OpenApiResponse(description="Слишком много запросов"),
        502: OpenApiResponse(description="Ошибка отправки через ChatFlow"),
    },
)
class PasswordResetRequestView(generics.GenericAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    throttle_classes = [PasswordResetRequestThrottle]
    serializer_class = RequestCodeSerializer

    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        phone = serializer.validated_data["phone"]
        cooldown = max(1, settings.OTP_RESEND_COOLDOWN_SECONDS)
        ttl = max(1, settings.OTP_TTL_SECONDS)
        reservation = _reserve_code(phone, cooldown, ttl)
        if reservation is not None:
            challenge, code = reservation
            try:
                chatflow_send_text(
                    phone,
                    f"Код для сброса пароля Safa: {code}\n"
                    f"Никому его не сообщайте. Действует {ceil(ttl / 60)} мин.",
                )
            except ChatFlowError:
                PasswordResetChallenge.objects.filter(
                    pk=challenge.pk,
                    code_digest=challenge.code_digest,
                    expires_at=challenge.expires_at,
                ).update(code_digest="", resend_at=None)
                logger.warning("ChatFlow password reset delivery failed")
                return Response(
                    {"detail": "Не удалось отправить код в WhatsApp. Попробуйте ещё раз."},
                    status=status.HTTP_502_BAD_GATEWAY,
                )

        # Use the same response for ineligible accounts and suppressed resends.
        return Response(
            {"retry_after": cooldown}, status=status.HTTP_202_ACCEPTED
        )


@extend_schema(
    tags=["Аутентификация"],
    responses={
        204: OpenApiResponse(description="Пароль обновлён"),
        400: OpenApiResponse(description="Неверный код или некорректный пароль"),
    },
)
class PasswordResetConfirmView(generics.GenericAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    serializer_class = PasswordResetConfirmSerializer

    def get_account(self, request, data):
        return _lock_eligible_user(phone_number=data["phone"])

    def success_response(self, user):
        return Response(status=status.HTTP_204_NO_CONTENT)

    @transaction.atomic
    def post(self, request):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = self.get_account(request, data)
        if user is None:
            return Response({"detail": INVALID_CODE}, status=status.HTTP_400_BAD_REQUEST)

        challenge = PasswordResetChallenge.objects.filter(user=user).first()
        max_attempts = max(1, settings.OTP_MAX_ATTEMPTS)
        if (
            not challenge
            or not challenge.code_digest
            or challenge.expires_at <= timezone.now()
            or challenge.attempts >= max_attempts
        ):
            return Response({"detail": INVALID_CODE}, status=status.HTTP_400_BAD_REQUEST)

        if not constant_time_compare(challenge.code_digest, _code_digest(user, data["code"])):
            challenge.attempts += 1
            challenge.save(update_fields=["attempts"])
            detail = (
                "Превышено число попыток. Запросите новый код."
                if challenge.attempts >= max_attempts else INVALID_CODE
            )
            return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)

        try:
            validate_password(data["password"], user)
        except ValidationError as exc:
            return Response({"password": exc.messages}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(data["password"])
        user.save(update_fields=["password"])
        challenge.code_digest = ""
        challenge.save(update_fields=["code_digest"])
        tokens = OutstandingToken.objects.filter(user=user, expires_at__gt=timezone.now())
        BlacklistedToken.objects.bulk_create(
            [BlacklistedToken(token_id=token_id) for token_id in tokens.values_list("pk", flat=True)],
            ignore_conflicts=True,
        )
        return self.success_response(user)


@extend_schema(
    tags=["Аутентификация"],
    responses={
        200: inline_serializer(
            "PasswordChangeTokens",
            fields={"access": serializers.CharField(), "refresh": serializers.CharField()},
        ),
        400: OpenApiResponse(description="Неверный код или некорректный пароль"),
        401: OpenApiResponse(description="Требуется вход в аккаунт"),
    },
)
class PasswordChangeView(PasswordResetConfirmView):
    authentication_classes = [JWTAuthentication]
    permission_classes = [IsAuthenticated]
    serializer_class = PasswordChangeSerializer

    def get_account(self, request, data):
        return _lock_eligible_user(pk=request.user.pk)

    def success_response(self, user):
        # Issue the new pair after blacklisting the previous refresh tokens.
        refresh = RefreshToken.for_user(user)
        return Response(
            {"access": str(refresh.access_token), "refresh": str(refresh)},
            headers={"Cache-Control": "no-store"},
        )
