"""Compatibility with every supported social-auth-core release (issue #289).

social-auth-core 6.0 removed MissingBackend, NotAllowedToDisconnect and
AuthTokenError, and started wrapping provider HTTP failures in its own
exceptions. Django 4.2-5.1 can only install the older releases, so these tests
run unchanged against both APIs: CI's Django matrix picks which one.
"""

from json import loads
from unittest.mock import Mock

import pytest
from django.http.request import HttpRequest
from django.test import override_settings
from rest_framework.exceptions import AuthenticationFailed
from social_core.exceptions import SocialAuthBaseException
from social_core.utils import requests
from social_django.utils import load_backend, load_strategy

from drf_social_oauth2 import generate_token
from drf_social_oauth2.authentication import SocialAuthentication
from drf_social_oauth2.backends import GoogleIdentityBackend
from drf_social_oauth2.compat import (
    is_disconnect_disallowed,
    is_missing_backend,
    provider_http_error,
)
from drf_social_oauth2.oauth2_endpoints import SocialTokenServer

UNKNOWN_BACKEND = 'no-such-backend'


def _wrapped_http_error(status_code: int, text: str) -> SocialAuthBaseException:
    """A provider HTTP failure the way social-auth-core 6.0+ raises it."""
    http_error = requests.HTTPError(response=Mock(status_code=status_code, text=text))
    error = SocialAuthBaseException()
    error.__cause__ = http_error
    return error


def _auth_request(content: str) -> HttpRequest:
    request = HttpRequest()
    request.META = {'HTTP_AUTHORIZATION': content}
    request.session = None
    return request


def _convert_token(mocker, backend: str) -> tuple[int, dict]:
    mocker.patch(
        'drf_social_oauth2.oauth2_grants.reverse_social_complete',
        return_value=f'/complete/{backend}/',
    )
    server = SocialTokenServer(
        request_validator=mocker.Mock(), token_generator=generate_token
    )
    _, body, status = server.create_token_response(
        uri='/auth/convert-token',
        http_method='POST',
        body={
            'grant_type': 'convert_token',
            'backend': backend,
            'client_id': 'compat-client',
            'token': 'social-token',
        },
    )
    return status, loads(body) if body else {}


class TestPredicates:
    def test_unknown_backend_is_recognised(self):
        with pytest.raises(SocialAuthBaseException) as excinfo:
            load_backend(load_strategy(), UNKNOWN_BACKEND, '/complete/x/')

        assert is_missing_backend(excinfo.value)
        assert not is_disconnect_disallowed(excinfo.value)

    def test_unrelated_errors_are_not_recognised(self):
        error = SocialAuthBaseException()

        assert not is_missing_backend(error)
        assert not is_disconnect_disallowed(error)
        assert provider_http_error(error) is None
        assert not is_missing_backend(ValueError())

    def test_raw_http_error_is_a_provider_http_error(self):
        error = requests.HTTPError(response=Mock(status_code=401))

        assert provider_http_error(error) is error

    def test_wrapped_http_error_is_unwrapped(self):
        error = _wrapped_http_error(401, 'body')

        assert provider_http_error(error) is error.__cause__


class TestSocialAuthentication:
    def test_unknown_backend_is_rejected(self, mocker):
        mocker.patch(
            'drf_social_oauth2.authentication.reverse_social_complete',
            return_value='/complete/x/',
        )

        with pytest.raises(AuthenticationFailed, match='Invalid backend'):
            SocialAuthentication().authenticate(
                _auth_request(f'Bearer {UNKNOWN_BACKEND} some-token')
            )

    def test_wrapped_provider_error_reports_status_only(self, mocker):
        load_backend_mock = mocker.patch(
            'drf_social_oauth2.authentication.load_backend'
        )
        load_backend_mock.return_value.do_auth.side_effect = _wrapped_http_error(
            401, 'sensitive-upstream-details'
        )

        with pytest.raises(AuthenticationFailed) as excinfo:
            SocialAuthentication().authenticate(
                _auth_request('Bearer facebook some-token')
            )

        assert 'HTTP 401' in str(excinfo.value)
        assert 'sensitive-upstream-details' not in str(excinfo.value)


class TestConvertTokenGrant:
    def test_unknown_backend_is_an_invalid_request(self, mocker):
        status, body = _convert_token(mocker, UNKNOWN_BACKEND)

        assert status == 400
        assert body == {
            'error': 'invalid_request',
            'error_description': 'Invalid backend parameter.',
        }

    def test_wrapped_provider_error_reports_status_only(self, mocker):
        load_backend_mock = mocker.patch('drf_social_oauth2.oauth2_grants.load_backend')
        load_backend_mock.return_value.do_auth.side_effect = _wrapped_http_error(
            401, 'sensitive-upstream-details'
        )

        status, body = _convert_token(mocker, 'facebook')

        assert status == 400
        assert body == {
            'error': 'invalid_request',
            'error_description': 'Backend responded with HTTP 401.',
        }


class TestGoogleIdentityUid:
    """The UID stays the email even though social-auth-core 6.0+ GoogleOAuth2
    keys on ``sub``: existing associations hold email UIDs."""

    def _backend(self) -> GoogleIdentityBackend:
        return GoogleIdentityBackend(
            strategy=load_strategy(request=None),
            redirect_uri='/complete/google-identity/',
        )

    def test_uid_is_the_normalized_email_by_default(self):
        backend = self._backend()
        response = {'sub': '1234', 'email': 'jane@googlemail.com'}

        assert backend.id_key() == 'email'
        assert (
            backend.get_user_id(backend.get_user_details(response), response)
            == 'jane@gmail.com'
        )

    @override_settings(SOCIAL_AUTH_GOOGLE_IDENTITY_USE_UNIQUE_USER_ID=True)
    def test_use_unique_user_id_selects_sub(self):
        backend = self._backend()
        response = {'sub': '1234', 'email': 'jane@gmail.com'}

        assert backend.id_key() == 'sub'
        assert (
            backend.get_user_id(backend.get_user_details(response), response)
            == '1234'
        )
