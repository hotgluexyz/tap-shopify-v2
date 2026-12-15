"""Tests for Shopify OAuth authentication."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import requests
from hotglue_etl_exceptions import InvalidCredentialsError
from hotglue_singer_sdk.helpers._secrets import SecretString

import tap_shopify_beta.auth as auth_module
from tap_shopify_beta.auth import (
    ShopifyOAuthAuthenticator,
    get_shop_name_from_config,
    has_refresh_token,
    refresh_oauth_token_on_401,
    shopify_oauth_token_url,
)


@pytest.fixture(autouse=True)
def reset_legacy_log_flag():
    """Isolate legacy refresh log state between tests."""
    auth_module._LEGACY_REFRESH_SKIP_LOGGED = False
    yield
    auth_module._LEGACY_REFRESH_SKIP_LOGGED = False


def _make_authenticator(config, logger=None):
    """Build a ShopifyOAuthAuthenticator with a minimal fake stream."""
    log = logger or logging.getLogger("tap-shopify-beta.tests.auth")
    tap = SimpleNamespace(_config=config, config=config, config_file=None, logger=log)
    stream = SimpleNamespace(
        _tap=tap,
        config=config,
        logger=log,
        tap_name="tap-shopify-beta",
    )
    return ShopifyOAuthAuthenticator(
        stream=stream,
        auth_endpoint=shopify_oauth_token_url(config),
    )


def _make_authenticator_split_config(stream_config, tap_config, logger=None):
    """Authenticator when stream.config and tap._config differ (executor jobs)."""
    log = logger or logging.getLogger("tap-shopify-beta.tests.auth")
    tap = SimpleNamespace(_config=tap_config, config=tap_config, config_file=None, logger=log)
    stream = SimpleNamespace(
        _tap=tap,
        config=stream_config,
        logger=log,
        tap_name="tap-shopify-beta",
    )
    return ShopifyOAuthAuthenticator(
        stream=stream,
        auth_endpoint=shopify_oauth_token_url(tap_config),
    )


def test_get_shop_name_from_config_strips_domain():
    """Shop slug is parsed from config shop values."""
    assert get_shop_name_from_config({"shop": "acme"}) == "acme"
    assert get_shop_name_from_config({"shop": "acme.myshopify.com"}) == "acme"
    assert get_shop_name_from_config({"shop": "https://acme.myshopify.com/admin"}) == "acme"


def test_oauth_request_body_refresh_grant():
    """Refresh uses grant_type refresh_token."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "refresh_token": "rt-fake",
    }
    body = _make_authenticator(config).oauth_request_body
    assert body["grant_type"] == "refresh_token"
    assert body["refresh_token"] == "rt-fake"


def test_oauth_request_body_requires_refresh_token():
    """Sync-time refresh only uses refresh_token grant."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
    }
    with pytest.raises(InvalidCredentialsError, match="refresh_token"):
        _make_authenticator(config).oauth_request_body


def test_has_refresh_token_treats_null_and_blank_as_absent():
    """Legacy configs may include refresh_token: null from JSON."""
    assert has_refresh_token({"refresh_token": "rt"}) is True
    assert has_refresh_token({"refresh_token": None}) is False
    assert has_refresh_token({"refresh_token": ""}) is False
    assert has_refresh_token({}) is False
    assert has_refresh_token({"refresh_token": SecretString(None)}) is False


def test_legacy_secret_string_refresh_token_null_is_permanent_token():
    """SDK wraps JSON null refresh_token as SecretString(None); must not refresh."""
    config = {
        "shop": "acme",
        "client_id": SecretString("cid"),
        "client_secret": SecretString("sec"),
        "access_token": SecretString("shpat-fake-token"),
        "refresh_token": SecretString(None),
    }
    authenticator = _make_authenticator(config)
    assert authenticator._legacy_permanent_token() == "shpat-fake-token"


def test_legacy_config_skips_refresh_and_logs(caplog):
    """Permanent-token configs do not trigger refresh when access_token is set."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake-token",
        "refresh_token": None,
    }
    logger = logging.getLogger("tap-shopify-beta.tests.legacy")
    with caplog.at_level(logging.INFO, logger=logger.name):
        authenticator = _make_authenticator(config, logger=logger)
        assert authenticator.is_token_valid() is True
    assert "Skipping OAuth token refresh" in caplog.text


def test_legacy_token_on_tap_config_only():
    """Token on tap._config must work when stream.config snapshot omits access_token."""
    stream_config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "refresh_token": None,
    }
    tap_config = {**stream_config, "access_token": "shpat-fake-token"}
    authenticator = _make_authenticator_split_config(stream_config, tap_config)
    assert authenticator.is_token_valid() is True


@patch("hotglue_singer_sdk.authenticators.OAuthAuthenticator.update_access_token")
def test_update_access_token_skips_hg_api_for_legacy(mock_super_update):
    """Legacy tokens must not hit Hotglue accesstoken or Shopify refresh endpoints."""
    stream_config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "refresh_token": None,
    }
    tap_config = {**stream_config, "access_token": "shpat-fake-token"}
    authenticator = _make_authenticator_split_config(stream_config, tap_config)
    authenticator.update_access_token()
    mock_super_update.assert_not_called()
    assert authenticator.access_token == "shpat-fake-token"


def test_expiring_without_refresh_token_is_not_legacy():
    """expires_in without refresh_token is not a permanent token; must not skip refresh."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake-token",
        "expires_in": 3600,
    }
    authenticator = _make_authenticator(config)
    assert authenticator._legacy_permanent_token() is None
    assert authenticator.is_token_valid() is False
    with pytest.raises(InvalidCredentialsError, match="refresh_token"):
        authenticator.oauth_request_body


def test_expiring_config_invalid_until_refreshed():
    """TTL-only expires_in with refresh_token forces refresh on first use."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake-token",
        "refresh_token": "shprt-fake",
        "expires_in": 3600,
    }
    authenticator = _make_authenticator(config)
    assert authenticator.is_token_valid() is False


def test_absolute_expiry_valid_without_in_memory_refresh_state():
    """Persisted epoch expires_in is honored across new authenticator instances."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake-token",
        "refresh_token": "shprt-fake",
        "expires_in": 2_000_000_000,
    }
    authenticator = _make_authenticator(config)
    assert authenticator.is_token_valid() is True


def test_refresh_oauth_token_on_401_skips_legacy_without_refresh_token():
    """401 must not trigger refresh when only a permanent access_token is configured."""
    stream_config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "refresh_token": None,
    }
    tap_config = {**stream_config, "access_token": "shpat-fake"}
    authenticator = _make_authenticator_split_config(stream_config, tap_config)
    stream = SimpleNamespace(
        _tap=authenticator._tap,
        config=stream_config,
        _oauth_401_refresh_attempted=False,
        authenticator=authenticator,
    )
    assert refresh_oauth_token_on_401(stream) is False


@patch.object(ShopifyOAuthAuthenticator, "update_access_token")
def test_refresh_oauth_token_on_401(mock_update):
    """401 with refresh_token invalidates cached state and refreshes once."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake",
        "refresh_token": "shprt-fake",
    }
    tap = SimpleNamespace(
        _config=config,
        config=config,
        config_file=None,
        logger=MagicMock(),
        confirm_fetch_access_token_support=lambda: False,
    )
    stream = SimpleNamespace(
        _tap=tap,
        config=config,
        logger=MagicMock(),
        _oauth_401_refresh_attempted=False,
        authenticator=_make_authenticator(config),
    )
    response = requests.Response()
    response.status_code = 401
    assert refresh_oauth_token_on_401(stream) is True
    mock_update.assert_called_once()
    assert refresh_oauth_token_on_401(stream) is False


@patch("hotglue_singer_sdk.authenticators.OAuthAuthenticator.update_access_token")
def test_auth_headers_use_shopify_header_not_bearer(mock_super_update):
    """Shopify Admin API uses X-Shopify-Access-Token."""
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-fake-token",
        "refresh_token": None,
    }
    authenticator = _make_authenticator(config)
    headers = authenticator.auth_headers
    mock_super_update.assert_not_called()
    assert headers["X-Shopify-Access-Token"] == "shpat-fake-token"
    assert "Authorization" not in headers


@patch("hotglue_singer_sdk.authenticators.requests.post")
def test_migrate_to_expiring_token_exchanges_once_and_persists(mock_post, tmp_path):
    """Flagged legacy token is exchanged for an expiring pair, written to config, and not exchanged again."""
    config_file = tmp_path / "config.json"
    config = {
        "shop": "acme",
        "client_id": "cid",
        "client_secret": "sec",
        "access_token": "shpat-legacy",
        "refresh_token": None,
        "migrate_to_expiring_token": True,
    }
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(
        {
            "access_token": "shpat-expiring",
            "refresh_token": "shprt-new",
            "expires_in": 3600,
            "refresh_token_expires_in": 7776000,
        }
    ).encode()
    mock_post.return_value = response
    authenticator = _make_authenticator(config)
    authenticator._tap.config_file = str(config_file)
    authenticator._tap.confirm_fetch_access_token_support = MagicMock(return_value=True)

    assert authenticator.auth_headers["X-Shopify-Access-Token"] == "shpat-expiring"

    mock_post.assert_called_once()
    assert mock_post.call_args.args[0] == "https://acme.myshopify.com/admin/oauth/access_token"
    assert mock_post.call_args.kwargs["data"] == {
        "client_id": "cid",
        "client_secret": "sec",
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": "shpat-legacy",
        "subject_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "requested_token_type": "urn:shopify:params:oauth:token-type:offline-access-token",
        "expiring": "1",
    }
    authenticator._tap.confirm_fetch_access_token_support.assert_not_called()
    saved = json.loads(config_file.read_text())
    assert saved["access_token"] == "shpat-expiring"
    assert saved["refresh_token"] == "shprt-new"
    assert saved["expires_in"] > 1_000_000_000

    fresh = _make_authenticator(json.loads(config_file.read_text()))
    assert fresh.auth_headers["X-Shopify-Access-Token"] == "shpat-expiring"
    mock_post.assert_called_once()
