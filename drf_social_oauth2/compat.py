"""
Compatibility with the social-auth-core exception API across major versions.

social-auth-core 6.0 (installed by social-auth-app-django 7.0+) replaced its
one-class-per-condition exceptions (``MissingBackend``,
``NotAllowedToDisconnect``, ``AuthTokenError``, ...) with a few category
classes that carry a machine-readable ``code``. It also stopped letting
``requests.HTTPError`` escape ``do_auth``: a provider HTTP failure now arrives
as a social-auth exception raised ``from`` the original ``HTTPError``.

Django 4.2 to 5.1 can only install the older social-auth-core, so both APIs
stay supported. The rest of the package asks the questions below instead of
importing condition-specific exception classes.
"""

from typing import Any

import requests
from social_core import exceptions as social_exceptions
from social_core.exceptions import SocialAuthBaseException

#: True when the installed social-auth-core predates 6.0.
LEGACY_SOCIAL_CORE_EXCEPTIONS: bool = hasattr(social_exceptions, 'MissingBackend')

if LEGACY_SOCIAL_CORE_EXCEPTIONS:
    from social_core.exceptions import AuthTokenError as TokenValidationError
else:
    from social_core.exceptions import AuthResponseError as TokenValidationError

__all__ = [
    'LEGACY_SOCIAL_CORE_EXCEPTIONS',
    'TokenValidationError',
    'is_disconnect_disallowed',
    'is_missing_backend',
    'provider_http_error',
    'token_validation_error',
]


def _has_code(error: BaseException, code: str) -> bool:
    return (
        isinstance(error, SocialAuthBaseException)
        and getattr(error, 'code', None) == code
    )


def is_missing_backend(error: BaseException) -> bool:
    """Whether *error* means the requested backend name is not configured."""
    if LEGACY_SOCIAL_CORE_EXCEPTIONS:
        return isinstance(error, social_exceptions.MissingBackend)
    return _has_code(error, 'backend_missing')


def is_disconnect_disallowed(error: BaseException) -> bool:
    """Whether *error* means the association is the user's only way to log in."""
    if LEGACY_SOCIAL_CORE_EXCEPTIONS:
        return isinstance(error, social_exceptions.NotAllowedToDisconnect)
    return _has_code(error, 'disconnect_disallowed')


def provider_http_error(error: BaseException) -> requests.HTTPError | None:
    """Return the provider HTTP failure behind *error*, if that is what it is.

    social-auth-core < 6.0 lets the ``requests.HTTPError`` escape unchanged.
    6.0+ wraps it, but chains the original as ``__cause__``, which still
    carries the provider's response.
    """
    if isinstance(error, requests.HTTPError):
        return error
    cause = error.__cause__
    if (
        isinstance(error, SocialAuthBaseException)
        and isinstance(cause, requests.HTTPError)
        and cause.response is not None
    ):
        return cause
    return None


def token_validation_error(
    backend: Any, message: str, *, claim: str, missing: bool = False
) -> SocialAuthBaseException:
    """Build the exception for a token whose claims fail validation.

    Args:
        backend: The social backend that rejected the token.
        message: Operator-facing detail. On social-auth-core 6.0+ it is stored
            in ``detail`` and ``str()`` of the exception is a generic message.
        claim: The claim that failed validation.
        missing: True when the claim is absent rather than wrong.

    Returns:
        An instance of :data:`TokenValidationError`.
    """
    if LEGACY_SOCIAL_CORE_EXCEPTIONS:
        return TokenValidationError(backend, message)
    return TokenValidationError(
        backend,
        message,
        code='missing_claim' if missing else 'invalid_claim',
        claim=claim,
        stage='token_validation',
    )
