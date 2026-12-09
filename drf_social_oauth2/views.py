"""
Views for drf-social-oauth2.

This module provides API views for OAuth2 token operations including:
- Token generation and conversion from social providers
- Token revocation
- Session invalidation
- Backend disconnection
"""

import logging
from json import loads as json_loads
from typing import Any

from django.contrib.auth.models import AbstractBaseUser
from django.db import IntegrityError
from django.db.transaction import TransactionManagementError
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from oauth2_provider.models import AccessToken, Application, RefreshToken
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.views.mixins import OAuthLibMixin
from oauthlib.oauth2.rfc6749.errors import (
    AccessDeniedError,
    InvalidClientError,
    InvalidRequestError,
    MissingClientIdError,
    UnsupportedGrantTypeError,
)
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework.status import (
    HTTP_204_NO_CONTENT,
    HTTP_400_BAD_REQUEST,
    HTTP_409_CONFLICT,
    HTTP_500_INTERNAL_SERVER_ERROR,
)
from rest_framework.views import APIView
from social_core.exceptions import SocialAuthBaseException
from social_django.utils import load_backend, load_strategy

from drf_social_oauth2.compat import is_disconnect_disallowed, is_missing_backend
from drf_social_oauth2.oauth2_backends import KeepRequestCore
from drf_social_oauth2.oauth2_endpoints import SocialTokenServer
from drf_social_oauth2.oauth2_validators import SocialTokenValidator
from drf_social_oauth2.serializers import (
    ConvertTokenSerializer,
    DisconnectBackendSerializer,
    InvalidateRefreshTokenSerializer,
    InvalidateSessionsSerializer,
    RevokeTokenSerializer,
)
from drf_social_oauth2.throttling import OptInScopedRateThrottle
from drf_social_oauth2.utils import reverse_social_complete

logger = logging.getLogger(__package__)


_EMAIL_UNIQUE_VIOLATION_SIGNATURES = (
    'duplicate key value violates unique constraint',  # PostgreSQL
    'duplicate entry',                                 # MySQL
    'unique constraint failed',                        # SQLite
)


def _is_email_already_exists(exc: BaseException) -> bool:
    """Return True if the exception represents a duplicate-email DB error.

    Matches PostgreSQL, MySQL, and SQLite unique-constraint signatures and
    walks the exception chain so we still detect the case when the original
    IntegrityError has been wrapped (e.g. into TransactionManagementError by
    a surrounding atomic block).
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        message = str(current).lower()
        if 'email' in message and any(
            sig in message for sig in _EMAIL_UNIQUE_VIOLATION_SIGNATURES
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def get_application(validated_data: dict[str, Any]) -> Application | None:
    """Retrieve an Application object based on the provided client_id.

    Args:
        validated_data: A dictionary containing the request validated data,
            expected to contain a 'client_id' key.

    Returns:
        The Application object if found, None otherwise.
    """
    client_id: str | None = validated_data.get('client_id')

    if not client_id:
        return None

    try:
        application = Application.objects.get(client_id=client_id)
    except Application.DoesNotExist:
        return None
    return application


class CsrfExemptMixin:
    """Mixin that exempts the view from CSRF requirements.

    Note:
        This should be the left-most mixin of a view to ensure proper
        method resolution order (MRO).
    """

    @method_decorator(csrf_exempt)
    def dispatch(self, *args: Any, **kwargs: Any) -> Response:
        return super().dispatch(*args, **kwargs)


class TokenView(CsrfExemptMixin, OAuthLibMixin, APIView):
    """Endpoint to provide access tokens.

    The endpoint is used in the following OAuth2 flows:
        - Authorization code
        - Password
        - Client credentials
    """

    server_class = oauth2_settings.OAUTH2_SERVER_CLASS
    validator_class = oauth2_settings.OAUTH2_VALIDATOR_CLASS
    oauthlib_backend_class = oauth2_settings.OAUTH2_BACKEND_CLASS
    permission_classes = (AllowAny,)
    # Opt-in throttling: dormant until a rate is configured for this scope.
    throttle_classes = (*api_settings.DEFAULT_THROTTLE_CLASSES, OptInScopedRateThrottle)
    drfso2_throttle_scope = 'drfso2-token'

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to generate access tokens.

        Args:
            request: The DRF request object.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response containing the access token or error details.
        """
        # Use the rest framework `.data` to fake the post body of the django request.
        mutable_data = request.data.copy()
        request._request.POST = request._request.POST.copy()
        for key, value in mutable_data.items():
            request._request.POST[key] = value

        try:
            url, headers, body, status = self.create_token_response(request._request)
        except AccessToken.DoesNotExist:
            return Response(
                data={
                    'invalid_grant': 'The access token of your Refresh Token does not exist.'
                },
                status=HTTP_400_BAD_REQUEST,
            )

        return Response(data=json_loads(body), status=status)


class ConvertTokenView(CsrfExemptMixin, OAuthLibMixin, APIView):
    """Endpoint to convert a social provider token to an OAuth2 access token.

    This view handles the conversion of tokens from social authentication
    providers (e.g., Facebook, Google) into OAuth2 access tokens that can
    be used with this application.
    """

    server_class = SocialTokenServer
    # SocialTokenValidator also accepts the server-injected stored secret, so
    # applications with hashed client secrets (django-oauth-toolkit >= 2.3
    # hashes on save) keep working. See its docstring for the security model.
    validator_class = SocialTokenValidator
    oauthlib_backend_class = KeepRequestCore
    permission_classes = (AllowAny,)
    # Opt-in throttling: dormant until a rate is configured for this scope.
    throttle_classes = (*api_settings.DEFAULT_THROTTLE_CLASSES, OptInScopedRateThrottle)
    drfso2_throttle_scope = 'drfso2-convert-token'

    def get_user(self, access_token: str) -> AbstractBaseUser | None:
        """Retrieve the user associated with an access token.

        Args:
            access_token: The access token string.

        Returns:
            The user object if found, None otherwise.
        """
        token = AccessToken.objects.filter(token=access_token).first()
        return token.user if token else None

    def prepare_response(self, data: dict[str, Any]) -> dict[str, Any]:
        """Add user information to the response data.

        Args:
            data: The response data dictionary.

        Returns:
            The response data with user information added if available.
        """
        user = self.get_user(data.get('access_token'))
        if user:
            # Custom AUTH_USER_MODELs are not required to define these fields;
            # a missing one must not 500 a conversion that already succeeded.
            data['user'] = {
                'email': getattr(user, 'email', ''),
                'first_name': getattr(user, 'first_name', ''),
                'last_name': getattr(user, 'last_name', ''),
            }
        return data

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to convert a social provider token.

        Args:
            request: The DRF request object containing grant_type, backend,
                client_id, and token.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response containing the OAuth2 access token or error details.
        """
        if 'client_secret' in request.data:
            logger.warning(
                'client_secret is present in the request data. '
                'Consider removing it for better security.'
            )
        serializer = ConvertTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        application = get_application(serializer.validated_data)
        if not application:
            return Response(
                {"detail": "The application for this client_id does not exist."},
                status=HTTP_400_BAD_REQUEST,
            )
        # Use the rest framework `.data` to fake the post body of the django request.
        request._request.POST = request._request.POST.copy()
        request._request.POST['client_secret'] = application.client_secret
        for key, value in serializer.validated_data.items():
            request._request.POST[key] = value

        try:
            url, headers, body, status = self.create_token_response(request._request)
        except InvalidClientError:
            return Response(
                data={'invalid_client': 'Missing client type.'},
                status=HTTP_400_BAD_REQUEST,
            )
        except MissingClientIdError as ex:
            return Response(
                data={'invalid_request': ex.description},
                status=HTTP_400_BAD_REQUEST,
            )
        except InvalidRequestError as ex:
            return Response(
                data={'invalid_request': ex.description},
                status=HTTP_400_BAD_REQUEST,
            )
        except UnsupportedGrantTypeError:
            return Response(
                data={'unsupported_grant_type': 'Missing grant type.'},
                status=HTTP_400_BAD_REQUEST,
            )
        except AccessDeniedError:
            return Response(
                {'access_denied': 'The token you provided is invalid or expired.'},
                status=HTTP_400_BAD_REQUEST,
            )
        except (IntegrityError, TransactionManagementError) as e:
            if _is_email_already_exists(e):
                return Response(
                    {
                        'code': 'email_already_exists',
                        'detail': (
                            'A user with this email already exists for a '
                            'different authentication method.'
                        ),
                        'backend': serializer.validated_data.get('backend'),
                    },
                    status=HTTP_409_CONFLICT,
                )
            return Response(
                {'error': 'Database error.'},
                status=HTTP_400_BAD_REQUEST,
            )
        except Exception:
            logger.exception('Unexpected error during token conversion')
            return Response(
                {'error': 'An unexpected error occurred.'},
                status=HTTP_500_INTERNAL_SERVER_ERROR,
            )

        data = self.prepare_response(json_loads(body))
        return Response(data, status=status)


class RevokeTokenView(CsrfExemptMixin, OAuthLibMixin, APIView):
    """Endpoint to revoke access or refresh tokens.

    Requires authentication. The token to revoke is extracted from the
    Authorization header.
    """

    server_class = oauth2_settings.OAUTH2_SERVER_CLASS
    # Accepts the server-injected stored secret so hashed client secrets work.
    validator_class = SocialTokenValidator
    oauthlib_backend_class = oauth2_settings.OAUTH2_BACKEND_CLASS
    permission_classes = (IsAuthenticated,)
    # Opt-in throttling: dormant until a rate is configured for this scope.
    throttle_classes = (*api_settings.DEFAULT_THROTTLE_CLASSES, OptInScopedRateThrottle)
    drfso2_throttle_scope = 'drfso2-revoke-token'

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to revoke a token.

        Args:
            request: The DRF request object containing client_id.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response with 204 status on success or error details.
        """
        if 'client_secret' in request.data:
            logger.warning(
                'client_secret is present in the request data. '
                'Consider removing it for better security.'
            )

        auth_header: str = request.META.get('HTTP_AUTHORIZATION', "")
        auth_header = auth_header.replace('Bearer ', '', 1)
        serializer = RevokeTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        application = get_application(serializer.validated_data)
        if not application:
            return Response(
                {"detail": "The application for this client_id does not exist."},
                status=HTTP_400_BAD_REQUEST,
            )

        # Use the rest framework `.data` to fake the post body of the django request.
        request._request.POST = request._request.POST.copy()
        request._request.POST['client_secret'] = application.client_secret
        request._request.POST['token'] = auth_header
        for key, value in serializer.validated_data.items():
            request._request.POST[key] = value

        url, headers, body, status = self.create_revocation_response(request._request)
        return Response(
            data=json_loads(body) if body else '', status=status if body else 204
        )


class InvalidateSessions(APIView):
    """Endpoint to delete all access tokens associated with a client id.

    Requires authentication. Deletes all access tokens for the authenticated
    user and the specified application.
    """

    permission_classes = (IsAuthenticated,)

    def get_object(self) -> AbstractBaseUser:
        """Get the authenticated user.

        Returns:
            The authenticated user object.
        """
        return self.request.user

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to invalidate all sessions.

        Args:
            request: The DRF request object containing client_id.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response with 204 status on success or error details.
        """
        serializer = InvalidateSessionsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        client_id: str = serializer.validated_data['client_id']

        try:
            app = Application.objects.get(client_id=client_id)
            AccessToken.objects.filter(user=self.get_object(), application=app).delete()
        except Application.DoesNotExist:
            return Response(
                {
                    "detail": "The application linked to the provided client_id could not be found."
                },
                status=HTTP_400_BAD_REQUEST,
            )

        return Response(status=HTTP_204_NO_CONTENT)


class InvalidateRefreshTokens(APIView):
    """Endpoint to invalidate all refresh tokens associated with a client id.

    Requires authentication. Deletes all refresh tokens for the authenticated
    user and the specified application.
    """

    permission_classes = (IsAuthenticated,)

    def get_object(self) -> AbstractBaseUser:
        """Get the authenticated user.

        Returns:
            The authenticated user object.
        """
        return self.request.user

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to invalidate all refresh tokens.

        Args:
            request: The DRF request object containing client_id.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response with 204 status on success or error details.
        """
        serializer = InvalidateRefreshTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        client_id: str = serializer.validated_data['client_id']

        try:
            app = Application.objects.get(client_id=client_id)
            RefreshToken.objects.filter(
                user=self.get_object(), application=app
            ).delete()
        except Application.DoesNotExist:
            return Response(
                {
                    "detail": "The application linked to the provided client_id could not be found."
                },
                status=HTTP_400_BAD_REQUEST,
            )
        return Response(status=HTTP_204_NO_CONTENT)


class DisconnectBackendView(APIView):
    """Endpoint to disconnect social auth backend providers.

    Requires authentication. Disconnects a social authentication provider
    (e.g., Facebook, Google) from the authenticated user's account.
    """

    permission_classes = (IsAuthenticated,)

    def get_object(self) -> AbstractBaseUser:
        """Get the authenticated user.

        Returns:
            The authenticated user object.
        """
        return self.request.user

    def post(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Handle POST request to disconnect a social backend.

        Args:
            request: The DRF request object containing backend and association_id.
            *args: Variable length argument list.
            **kwargs: Arbitrary keyword arguments.

        Returns:
            Response with 204 status on success or error details.
        """
        serializer = DisconnectBackendSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        backend_name: str = serializer.validated_data['backend']
        association_id: int = serializer.validated_data['association_id']
        strategy = load_strategy(request=request)
        try:
            backend = load_backend(
                strategy, backend_name, reverse_social_complete(backend_name)
            )
        except SocialAuthBaseException as e:
            if not is_missing_backend(e):
                raise
            return Response(
                {"backend": ["Invalid backend."]}, status=HTTP_400_BAD_REQUEST
            )

        try:
            backend.disconnect(
                user=self.get_object(), association_id=association_id, **kwargs
            )
        except SocialAuthBaseException as e:
            if is_disconnect_disallowed(e):
                # The association is the user's only way to log in. A client
                # error, not a server crash. Hardcoded message: exception text
                # must not flow to API clients (CodeQL py/stack-trace-exposure).
                return Response(
                    {
                        "detail": "This social account cannot be disconnected "
                        "because it is your only way to log in."
                    },
                    status=HTTP_400_BAD_REQUEST,
                )
            logger.exception('Failed to disconnect social backend.')
            return Response(
                {"detail": "Unable to disconnect the specified backend."},
                status=HTTP_400_BAD_REQUEST,
            )
        return Response(status=HTTP_204_NO_CONTENT)
