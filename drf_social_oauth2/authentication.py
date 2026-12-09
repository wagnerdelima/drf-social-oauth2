"""
Authentication backends for drf-social-oauth2.

This module provides authentication classes that integrate python-social-auth
with Django REST Framework.
"""

from collections.abc import Callable
from functools import wraps
from logging import getLogger
from typing import Any, TypeVar

from django.contrib.auth.models import AbstractBaseUser
from rest_framework import HTTP_HEADER_ENCODING
from rest_framework.authentication import BaseAuthentication, get_authorization_header
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from social_core.exceptions import SocialAuthBaseException
from social_core.utils import requests
from social_django.utils import load_backend, load_strategy

from drf_social_oauth2.compat import is_missing_backend, provider_http_error
from drf_social_oauth2.utils import reverse_social_complete

log = getLogger(__name__)

F = TypeVar('F', bound=Callable[..., Any])


def validator(function: F) -> F:
    """Decorator to validate the Authorization header format.

    Validates that the Authorization header follows the format:
        Bearer <backend> <token>

    Args:
        function: The authenticate method to wrap.

    Returns:
        The wrapped function that validates headers before calling authenticate.

    Raises:
        AuthenticationFailed: When the header format is invalid.
    """
    @wraps(function)
    def wrapper_validation(
        *args: Any, **kwargs: Any
    ) -> tuple[AbstractBaseUser, str] | None:
        request = args[1]
        auth_header = get_authorization_header(request).decode(HTTP_HEADER_ENCODING)
        auth: list[str] = auth_header.split()

        if not auth or auth[0].lower() != 'bearer':
            return None

        if len(auth) == 1:
            raise AuthenticationFailed('Invalid token header. No backend provided.')
        elif len(auth) == 2:
            raise AuthenticationFailed('Invalid token header. No credentials provided.')
        elif len(auth) > 3:
            raise AuthenticationFailed(
                'Invalid token header. Token string should not contain spaces.'
            )

        return function(*args, backend=auth[1], token=auth[2], **kwargs)

    return wrapper_validation  # type: ignore[return-value]


class SocialAuthentication(BaseAuthentication):
    """Authentication backend using python-social-auth.

    Clients authenticate by passing a token in the Authorization header:
        Authorization: Bearer <backend> <token>

    Example:
        Authorization: Bearer facebook 401f7ac837da42b97f613d789819ff93537bee6a

    Attributes:
        www_authenticate_realm: The realm name for WWW-Authenticate header.

    Raises:
        AuthenticationFailed: When token is invalid, backend is missing,
            or credentials are malformed.
    """

    www_authenticate_realm: str = 'api'

    @validator
    def authenticate(
        self, request: Request, **kwargs: Any
    ) -> tuple[AbstractBaseUser, str] | None:
        """Authenticate the request using a social provider token.

        Args:
            request: The DRF request object.
            **kwargs: Must contain 'token' and 'backend' keys (injected by validator).

        Returns:
            A tuple of (user, token) if authentication succeeds, None otherwise.

        Raises:
            AuthenticationFailed: When authentication fails.
        """
        token: str = kwargs['token']
        backend_name: str = kwargs['backend']
        strategy = load_strategy(request=request)

        try:
            backend = load_backend(
                strategy,
                backend_name,
                reverse_social_complete(backend_name),
            )
            user = backend.do_auth(access_token=token)
        except (requests.HTTPError, SocialAuthBaseException) as e:
            if is_missing_backend(e):
                raise AuthenticationFailed('Invalid token header. Invalid backend.')
            http_error = provider_http_error(e)
            if http_error is None:
                raise
            # The provider's response body may carry sensitive or unbounded
            # content — log it for operators, return only the status code.
            log.warning(
                'Social backend %s rejected the token with HTTP %s: %s',
                backend_name,
                http_error.response.status_code,
                http_error.response.text,
            )
            raise AuthenticationFailed(
                f'Backend responded with HTTP {http_error.response.status_code}.'
            )

        if not user:
            raise AuthenticationFailed('Bad credentials')
        if not user.is_active:
            raise AuthenticationFailed('User inactive or deleted.')
        return user, token

    def authenticate_header(self, request: Request) -> str:
        """Return the WWW-Authenticate header value.

        Args:
            request: The DRF request object.

        Returns:
            The WWW-Authenticate header value for Bearer authentication.
        """
        return f'Bearer backend realm="{self.www_authenticate_realm}"'
