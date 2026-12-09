import pytest

from security_config import (
    SecurityConfigurationError,
    load_required_secret_key,
    resolve_session_cookie_secure,
)


def test_secret_key_requires_configuration():
    with pytest.raises(SecurityConfigurationError, match="SECRET_KEY must be configured"):
        load_required_secret_key({})


def test_secret_key_rejects_short_values():
    with pytest.raises(SecurityConfigurationError, match="at least 32 characters"):
        load_required_secret_key({"SECRET_KEY": "too-short"})


def test_secret_key_accepts_long_configured_value():
    value = "x" * 64
    assert load_required_secret_key({"SECRET_KEY": value}) == value


def test_secure_cookie_defaults_by_environment():
    assert resolve_session_cookie_secure({"APP_ENV": "development"}) is False
    assert resolve_session_cookie_secure({"APP_ENV": "test"}) is False
    assert resolve_session_cookie_secure({"APP_ENV": "staging"}) is True
    assert resolve_session_cookie_secure({"APP_ENV": "production"}) is True


def test_production_cannot_disable_secure_cookies():
    with pytest.raises(SecurityConfigurationError, match="must be true in production"):
        resolve_session_cookie_secure({
            "APP_ENV": "production",
            "SESSION_COOKIE_SECURE": "false",
        })


def test_cookie_setting_rejects_ambiguous_values():
    with pytest.raises(SecurityConfigurationError, match="true or false"):
        resolve_session_cookie_secure({
            "APP_ENV": "development",
            "SESSION_COOKIE_SECURE": "sometimes",
        })


def test_staging_cannot_disable_secure_cookies_without_loopback_exception():
    with pytest.raises(SecurityConfigurationError, match="production/staging"):
        resolve_session_cookie_secure({
            "APP_ENV": "staging",
            "SESSION_COOKIE_SECURE": "false",
        })


def test_loopback_staging_may_explicitly_disable_secure_cookie():
    assert resolve_session_cookie_secure({
        "APP_ENV": "staging",
        "SESSION_COOKIE_SECURE": "false",
        "ALLOW_INSECURE_STAGING_COOKIE": "true",
    }) is False


def test_csrf_is_enabled_by_default_and_cannot_be_disabled_in_staging():
    from security_config import resolve_csrf_enabled

    assert resolve_csrf_enabled({"APP_ENV": "development"}) is True
    assert resolve_csrf_enabled({"APP_ENV": "test", "WTF_CSRF_ENABLED": "false"}) is False
    with pytest.raises(SecurityConfigurationError, match="cannot be disabled"):
        resolve_csrf_enabled({"APP_ENV": "staging", "WTF_CSRF_ENABLED": "false"})


def test_csrf_setting_rejects_ambiguous_values():
    from security_config import resolve_csrf_enabled

    with pytest.raises(SecurityConfigurationError, match="true or false"):
        resolve_csrf_enabled({"APP_ENV": "development", "WTF_CSRF_ENABLED": "sometimes"})


def test_rate_limits_are_enabled_by_default():
    from security_config import resolve_rate_limits_enabled

    assert resolve_rate_limits_enabled({}) is True
    assert resolve_rate_limits_enabled({"APP_ENV": "development"}) is True


def test_production_and_staging_cannot_disable_rate_limits():
    from security_config import resolve_rate_limits_enabled

    for environment in ("production", "prod", "staging"):
        with pytest.raises(SecurityConfigurationError, match="cannot be disabled"):
            resolve_rate_limits_enabled({
                "APP_ENV": environment,
                "RATE_LIMITS_ENABLED": "false",
            })


def test_rate_limit_setting_rejects_ambiguous_values():
    from security_config import resolve_rate_limits_enabled

    with pytest.raises(SecurityConfigurationError, match="true or false"):
        resolve_rate_limits_enabled({
            "APP_ENV": "development",
            "RATE_LIMITS_ENABLED": "sometimes",
        })


def test_test_environment_can_explicitly_disable_rate_limits():
    from security_config import resolve_rate_limits_enabled

    assert resolve_rate_limits_enabled({
        "APP_ENV": "test",
        "RATE_LIMITS_ENABLED": "false",
    }) is False


def test_application_uses_https_preferred_scheme_for_staging_and_production():
    from app import APP_ENV, app

    expected = "https" if APP_ENV in {"production", "prod", "staging"} else "http"
    assert app.config["PREFERRED_URL_SCHEME"] == expected


def test_local_staging_launcher_overrides_preferred_scheme_to_loopback_http():
    from pathlib import Path

    launcher = Path(__file__).with_name("run_staging.py").read_text()
    assert 'app.config["PREFERRED_URL_SCHEME"] = "http"' in launcher
    assert 'app.run(host="127.0.0.1"' in launcher
