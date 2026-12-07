import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest
import requests
from django.core.cache import cache
from django.db import connection, connections
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.users.models import CourierKYC, PasswordResetChallenge, User

PHONE = "996700123499"
OLD_PASSWORD = "Mountain-River-39"
NEW_PASSWORD = "Crimson-Ridge-52"


@pytest.fixture
def chatflow(settings, monkeypatch):
    cache.clear()
    settings.CHATFLOW_TOKEN = "test-token"
    settings.CHATFLOW_FLOW_ID = "test-flow"
    settings.ENABLE_DEBUG_OTP_ENDPOINT = True
    settings.DEMO_OTP_CODE = "111111"
    settings.STATIC_OTP = {PHONE: "222222"}
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
    settings.OTP_RESEND_COOLDOWN_SECONDS = 60
    settings.OTP_TTL_SECONDS = 300
    settings.OTP_MAX_ATTEMPTS = 5
    response = Mock(ok=True)
    response.json.return_value = {"success": True}
    sender = Mock(return_value=response)
    monkeypatch.setattr("apps.users.chatflow.requests.get", sender)
    yield sender
    cache.clear()


def request_code(client, phone=PHONE):
    return client.post(reverse("password-reset-request"), {"phone": phone}, format="json")


def confirm(client, code, password=NEW_PASSWORD, phone=PHONE):
    return client.post(
        reverse("password-reset-confirm"),
        {"phone": phone, "code": code, "password": password},
        format="json",
    )


def sent_code(chatflow):
    params = chatflow.call_args.kwargs["params"]
    assert params["recipient"] == PHONE
    return re.search(r"Код для сброса пароля Safa: ([0-9]{6})", params["msg"])[1]


def login(client, password):
    return client.post(
        reverse("login"), {"phone_number": PHONE, "password": password}, format="json"
    )


@pytest.mark.django_db
@pytest.mark.parametrize("role", [User.Roles.CLIENT, User.Roles.CARRIER])
def test_whatsapp_reset_changes_password_and_preserves_login_rules(chatflow, role, monkeypatch):
    user = User.objects.create_user(PHONE, OLD_PASSWORD, role=role, is_verify=True)
    if role == User.Roles.CARRIER:
        CourierKYC.objects.create(user=user, status=CourierKYC.Status.APPROVED)
    monkeypatch.setattr("apps.users.password_reset.generate_otp", lambda *, length: "084943")
    client = APIClient()
    before = login(client, OLD_PASSWORD)
    assert before.status_code == 200

    response = request_code(client)
    assert response.status_code == 202
    assert response.json() == {"retry_after": 60}
    code = sent_code(chatflow)
    assert code == "084943"
    assert request_code(client).status_code == 202
    assert chatflow.call_count == 1
    assert PasswordResetChallenge.objects.get(user=user).code_digest != code

    assert confirm(client, "111111").status_code == 400
    assert confirm(client, "222222").status_code == 400
    weak = confirm(client, code, "12345678")
    assert weak.status_code == 400
    assert "password" in weak.json()
    assert confirm(client, code).status_code == 204
    assert confirm(client, code, "Another-Password-78").status_code == 400

    assert login(client, OLD_PASSWORD).status_code == 401
    assert login(client, NEW_PASSWORD).status_code == 200
    refresh = client.post(
        reverse("token_refresh"), {"refresh": before.json()["refresh"]}, format="json"
    )
    assert refresh.status_code == 401
    user.refresh_from_db()
    assert user.is_active and user.is_verify and user.role == role


@pytest.mark.django_db
def test_no_message_for_ineligible_accounts(chatflow):
    client = APIClient()
    responses = [request_code(client)]
    user = User.objects.create_user(PHONE, OLD_PASSWORD)
    responses.append(request_code(client))
    user.is_verify = True
    user.is_active = False
    user.save(update_fields=["is_verify", "is_active"])
    responses.append(request_code(client))
    assert all(response.status_code == 202 for response in responses)
    assert all(response.json() == responses[0].json() for response in responses)
    assert confirm(client, "123456").status_code == 400
    assert not PasswordResetChallenge.objects.exists()
    chatflow.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize("role", [User.Roles.CLIENT, User.Roles.CARRIER])
def test_change_password_replaces_tokens_without_requiring_a_new_login(chatflow, role):
    user = User.objects.create_user(PHONE, OLD_PASSWORD, role=role, is_verify=True)
    if role == User.Roles.CARRIER:
        CourierKYC.objects.create(user=user, status=CourierKYC.Status.APPROVED)
    client = APIClient()
    original = login(client, OLD_PASSWORD).json()
    assert request_code(client).status_code == 202
    data = {"code": sent_code(chatflow), "password": NEW_PASSWORD}
    endpoint = reverse("password-change")
    assert client.post(endpoint, data, format="json").status_code == 401

    client.credentials(HTTP_AUTHORIZATION=f"Bearer {original['access']}")
    changed = client.post(endpoint, data, format="json")
    assert changed.status_code == 200
    tokens = changed.json()
    assert tokens["refresh"] != original["refresh"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    profile = client.get(reverse("profile"))
    assert profile.status_code == 200
    assert profile.json()["role"] == role
    assert client.post(endpoint, data, format="json").status_code == 400

    refresh_url = reverse("token_refresh")
    assert client.post(refresh_url, {"refresh": original["refresh"]}, format="json").status_code == 401
    assert client.post(refresh_url, {"refresh": tokens["refresh"]}, format="json").status_code == 200
    assert login(client, OLD_PASSWORD).status_code == 401
    assert login(client, NEW_PASSWORD).status_code == 200


@pytest.mark.django_db
def test_expiry_attempt_limit_and_resend(chatflow, settings, monkeypatch):
    settings.OTP_MAX_ATTEMPTS = 2
    codes = iter(["417531", "104583", "913817"])
    monkeypatch.setattr("apps.users.password_reset.generate_otp", lambda *, length: next(codes))
    user = User.objects.create_user(PHONE, OLD_PASSWORD, is_verify=True)
    client = APIClient()
    assert request_code(client).status_code == 202
    expired = sent_code(chatflow)
    PasswordResetChallenge.objects.filter(user=user).update(
        expires_at=timezone.now() - timedelta(seconds=1),
        resend_at=timezone.now() - timedelta(seconds=1),
    )
    assert confirm(client, expired).status_code == 400
    assert request_code(client).status_code == 202
    locked = sent_code(chatflow)
    assert confirm(client, expired).status_code == 400
    assert confirm(client, "382713").status_code == 400
    assert confirm(client, locked).status_code == 400

    PasswordResetChallenge.objects.filter(user=user).update(resend_at=timezone.now())
    assert request_code(client).status_code == 202
    assert confirm(client, sent_code(chatflow)).status_code == 204


@pytest.mark.django_db
def test_delivery_failure_allows_retry(chatflow):
    User.objects.create_user(PHONE, OLD_PASSWORD, is_verify=True)
    client = APIClient()
    chatflow.side_effect = requests.Timeout
    assert request_code(client).status_code == 502
    assert confirm(client, sent_code(chatflow)).status_code == 400
    chatflow.side_effect = None
    assert request_code(client).status_code == 202
    assert confirm(client, sent_code(chatflow)).status_code == 204


@pytest.mark.django_db(transaction=True)
def test_concurrent_confirmations_only_use_code_once(chatflow):
    if not connection.features.has_select_for_update:
        pytest.skip("Requires PostgreSQL row locks")
    User.objects.create_user(PHONE, OLD_PASSWORD, is_verify=True)
    assert request_code(APIClient()).status_code == 202
    code = sent_code(chatflow)
    start = Barrier(2, timeout=10)

    def submit(password):
        try:
            start.wait()
            return confirm(APIClient(), code, password).status_code
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(submit, [NEW_PASSWORD, "Another-Password-78"]))
    assert sorted(results) == [204, 400]
