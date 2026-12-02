"""Guards for settings whose value depends on how they are merged across environments."""

import importlib
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import sentry_sdk
from django.core.exceptions import ImproperlyConfigured

from evan.settings import base as base_settings


def _noop_init(*_args: Any, **_kwargs: Any) -> None:
    """Swallow ``sentry_sdk.init`` calls while importing settings."""


def _import_production(
    monkeypatch: pytest.MonkeyPatch,
    init: Callable[..., None] = _noop_init,
    **env: str | None,
) -> ModuleType:
    """Import production settings with a clean environment and no Sentry client.

    :param monkeypatch: pytest monkeypatch fixture.
    :param init: replacement for ``sentry_sdk.init``; a no-op by default.
    :param env: environment overrides; None removes the variable.
    :returns: The freshly imported production settings module.
    """
    monkeypatch.setattr(sentry_sdk, "init", init)
    monkeypatch.setenv("DJANGO_SECRET_KEY", "test")
    monkeypatch.setenv("DJANGO_ALLOWED_HOST", "evan.ugent.be")
    monkeypatch.setenv("DATABASE_URL", "mysql://build@localhost/build")
    monkeypatch.setenv("UGENT_TENANT_ID", "test-tenant")
    monkeypatch.setenv("REDIS_URL", "redis://redis.example:6379")
    monkeypatch.delenv("REDIS_CACHE_DB", raising=False)
    monkeypatch.delenv("REDIS_HUEY_DB", raising=False)
    monkeypatch.delenv("SENTRY_DJANGO_DSN", raising=False)
    monkeypatch.delenv("NOMAD_IP_http", raising=False)
    for key, value in env.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)

    module_name = "evan.settings.production"
    sys.modules.pop(module_name, None)
    original_dev_mode = base_settings.DJANGO_VITE["default"]["dev_mode"]
    try:
        return importlib.import_module(module_name)
    finally:
        sys.modules.pop(module_name, None)
        base_settings.DJANGO_VITE["default"]["dev_mode"] = original_dev_mode


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"DJANGO_ALLOWED_HOST": "evan.ugent.be"}, ("evan.ugent.be",)),
        ({"DJANGO_ALLOWED_HOST": "example.org"}, ("example.org",)),
        (
            {"DJANGO_ALLOWED_HOST": "example.org", "NOMAD_IP_http": "10.0.0.7"},
            ("example.org", "10.0.0.7"),
        ),
    ],
)
def test_production_allowed_hosts_follow_env(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str | None],
    expected: tuple[str, ...],
) -> None:
    """``ALLOWED_HOSTS`` follows ``DJANGO_ALLOWED_HOST`` and accepts the Nomad IP.

    :param monkeypatch: pytest monkeypatch fixture.
    :param env: environment overrides for the import.
    :param expected: expected ``ALLOWED_HOSTS``.
    """
    production = _import_production(monkeypatch, **env)

    assert expected == production.ALLOWED_HOSTS
    assert [f"https://{expected[0]}"] == production.CSRF_TRUSTED_ORIGINS


@pytest.mark.parametrize("value", [None, "", "  "])
def test_production_requires_allowed_host(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """A missing host must fail at startup, not serve 400s behind a healthy check.

    :param monkeypatch: pytest monkeypatch fixture.
    :param value: invalid value for the setting.
    """
    with pytest.raises(ImproperlyConfigured, match="DJANGO_ALLOWED_HOST must be set"):
        _import_production(monkeypatch, DJANGO_ALLOWED_HOST=value)


@pytest.mark.parametrize(
    "value",
    ["https://evan.ugent.be", "evan.ugent.be/path", "evan.ugent.be:443", "*", "evan,ugent.be", "ev an.ugent.be"],
)
def test_production_rejects_a_non_bare_allowed_host(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    """``DJANGO_ALLOWED_HOST`` is a bare hostname, not a URL, port or wildcard.

    :param monkeypatch: pytest monkeypatch fixture.
    :param value: invalid value for the setting.
    """
    with pytest.raises(ImproperlyConfigured, match="bare hostname"):
        _import_production(monkeypatch, DJANGO_ALLOWED_HOST=value)


@pytest.mark.parametrize("value", [None, "", "DJANGO_SECRET_KEY"])
def test_production_requires_secret_key(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """The placeholder secret key must not reach production.

    :param monkeypatch: pytest monkeypatch fixture.
    :param value: invalid value for the setting.
    """
    with pytest.raises(ImproperlyConfigured, match="DJANGO_SECRET_KEY"):
        _import_production(monkeypatch, DJANGO_SECRET_KEY=value)


@pytest.mark.parametrize(
    ("env", "expected_cache", "expected_huey"),
    [
        ({}, "redis://redis.example:6379/0", "redis://redis.example:6379/1"),
        (
            {"REDIS_CACHE_DB": "4", "REDIS_HUEY_DB": "5"},
            "redis://redis.example:6379/4",
            "redis://redis.example:6379/5",
        ),
        (
            {"REDIS_URL": "redis://redis.example:6379/"},
            "redis://redis.example:6379/0",
            "redis://redis.example:6379/1",
        ),
        (
            {"REDIS_URL": "rediss://default:p%40ss@redis.example:6379"},
            "rediss://default:p%40ss@redis.example:6379/0",
            "rediss://default:p%40ss@redis.example:6379/1",
        ),
        (
            {"REDIS_CACHE_DB": "31", "REDIS_HUEY_DB": "1"},
            "redis://redis.example:6379/31",
            "redis://redis.example:6379/1",
        ),
    ],
)
def test_redis_databases_are_configurable(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str | None],
    expected_cache: str,
    expected_huey: str,
) -> None:
    """The cache and huey logical DBs come from env vars, with the evan defaults.

    :param monkeypatch: pytest monkeypatch fixture.
    :param env: environment overrides for the import.
    :param expected_cache: expected cache URL.
    :param expected_huey: expected huey URL.
    """
    production = _import_production(monkeypatch, **env)

    assert production.CACHES["default"]["LOCATION"] == expected_cache
    assert production.CACHES["default"]["KEY_PREFIX"] == "evan"
    assert production.HUEY["connection"]["url"] == expected_huey


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({"REDIS_CACHE_DB": "abc"}, "must be a non-negative integer"),
        ({"REDIS_HUEY_DB": "-1"}, "must be a non-negative integer"),
        ({"REDIS_CACHE_DB": "²"}, "must be a non-negative integer"),
        ({"REDIS_CACHE_DB": "32"}, "must be between 0 and 31"),
        ({"REDIS_CACHE_DB": "7", "REDIS_HUEY_DB": "7"}, "must differ"),
        ({"REDIS_URL": "redis://redis.example:6379/5"}, "must not include a database path"),
        ({"REDIS_URL": "http://redis.example:6379"}, "must be a redis:// or rediss:// URL"),
    ],
)
def test_redis_settings_reject_invalid_config(
    monkeypatch: pytest.MonkeyPatch,
    env: dict[str, str | None],
    message: str,
) -> None:
    """Invalid shared-Valkey settings fail at import instead of at first use.

    :param monkeypatch: pytest monkeypatch fixture.
    :param env: environment overrides for the import.
    :param message: expected error message fragment.
    """
    with pytest.raises(ImproperlyConfigured, match=message):
        _import_production(monkeypatch, **env)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_production_requires_redis_url(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    """A missing Valkey URL must fail at startup, not at the first request.

    :param monkeypatch: pytest monkeypatch fixture.
    :param value: invalid value for the setting.
    """
    with pytest.raises(ImproperlyConfigured, match="REDIS_URL must be set"):
        _import_production(monkeypatch, REDIS_URL=value)


def test_production_compressor_cache_is_local(monkeypatch: pytest.MonkeyPatch) -> None:
    """Offline compression must not reach Redis during the image build.

    :param monkeypatch: pytest monkeypatch fixture.
    """
    production = _import_production(monkeypatch)

    assert production.COMPRESS_CACHE_BACKEND == "staticfiles"


def test_production_sentry_init_options_are_supported(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sentry config must only use options the installed SDK still accepts.

    The Docker build imports production settings for real, so an option removed
    by an SDK upgrade breaks the image build while mocked tests stay green.
    ``_get_options`` is the SDK's own validator; it also resolves the
    ``data_collection`` defaults, so the assertions cover the privacy policy.

    :param monkeypatch: pytest monkeypatch fixture.
    """
    resolved: dict[str, Any] = {}

    def recording_init(*args: Any, **kwargs: Any) -> None:
        resolved.update(sentry_sdk.client._get_options(*args, **kwargs))

    _import_production(monkeypatch, init=recording_init)
    data_collection = resolved["data_collection"]

    assert data_collection["user_info"] is False
    assert data_collection["http_bodies"] == []
    assert data_collection["queues"] is False
    assert data_collection["database_query_data"] is False
    assert data_collection["stack_frame_variables"] is False
    assert data_collection["cookies"] == {"mode": "off"}
    assert data_collection["url_query_params"] == {"mode": "off"}
    assert data_collection["http_headers"]["request"]["mode"] == "denylist"


def test_production_sentry_release_follows_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The image build SHA and environment reach Sentry.

    :param monkeypatch: pytest monkeypatch fixture.
    """
    captured: dict[str, Any] = {}

    def recording_init(*_args: Any, **kwargs: Any) -> None:
        captured.update(kwargs)

    _import_production(monkeypatch, init=recording_init, DJANGO_ENV="tst", GIT_REV="abc123")

    assert captured["release"] == "abc123"
    assert captured["environment"] == "tst"


_SETTINGS_PROBE = """
import sentry_sdk
sentry_sdk.init = lambda *args, **kwargs: None
import evan.settings as s
print(s.DEBUG, s.ENV, s.ALLOWED_HOSTS[0])
"""


def _settings_subprocess_env(**overrides: str) -> dict[str, str]:
    """Build an environment for importing ``evan.settings`` in a subprocess.

    :param overrides: values that replace the defaults.
    :returns: The environment for the subprocess.
    """
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "evan.settings",
        "DJANGO_ENV": "tst",
        "DJANGO_SECRET_KEY": "test",
        "DJANGO_ALLOWED_HOST": "evantst.ugent.be",
        "DATABASE_URL": "mysql://build@localhost/build",
        "UGENT_TENANT_ID": "test-tenant",
        "REDIS_URL": "redis://redis.example:6379",
    }
    env.update(overrides)
    for key in ("SENTRY_DJANGO_DSN", "REDIS_CACHE_DB", "REDIS_HUEY_DB", "NOMAD_IP_http"):
        env.pop(key, None)
    return env


def test_tst_env_selects_production_settings() -> None:
    """``DJANGO_ENV=tst`` selects the production-like settings module."""
    result = subprocess.run(
        [sys.executable, "-c", _SETTINGS_PROBE],
        cwd=Path(__file__).resolve().parents[1],
        env=_settings_subprocess_env(),
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.stdout.strip() == "False tst evantst.ugent.be"


def test_unknown_django_env_fails() -> None:
    """A typo in ``DJANGO_ENV`` must not silently select development settings."""
    result = subprocess.run(
        [sys.executable, "-c", "import evan.settings"],
        cwd=Path(__file__).resolve().parents[1],
        env=_settings_subprocess_env(DJANGO_ENV="prd"),
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode != 0
    assert "Unknown DJANGO_ENV" in result.stderr
