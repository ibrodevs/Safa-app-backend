from apps.users.views import *
from rest_framework import routers
from django.urls import path, include
from rest_framework_simplejwt.views import TokenRefreshView
from apps.users.password_reset import PasswordChangeView, PasswordResetConfirmView, PasswordResetRequestView
router = routers.DefaultRouter()




urlpatterns = [
    path("register/", RegisterView.as_view(), name='reg'),
    path('token/', VerifiedTokenObtainPairView.as_view(), name='login'),
    path("kyc/cancel/", CourierKYCCancelView.as_view(), name="courier-kyc-cancel"),
    path('token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('debug-code/', DebugRequestCodeView.as_view(), name='debug-code'),
    path("selfie/", SelfieWithIdCardView.as_view(), name="kyc-selfie"),
    path('whatsapp-code/', RequestCodeWhatsAppView.as_view(), name='wha_code'),
    path('verify/', VerifyCodeView.as_view(), name='verify'),
    path('password-reset/request/', PasswordResetRequestView.as_view(), name='password-reset-request'),
    path('password-reset/confirm/', PasswordResetConfirmView.as_view(), name='password-reset-confirm'),
    path('password-change/', PasswordChangeView.as_view(), name='password-change'),
    path('profile/', UserProfileView.as_view(), name='profile'),
    path('delete-account/', DeleteAccountView.as_view(), name='delete-account'),
    path('carrier-wait/', CarrierLoginView.as_view(), name='carrier-wait'),
    path('profile/<int:pk>', UserProfileView.as_view(), name='profile_id'),
    path("", include(router.urls)),
]
