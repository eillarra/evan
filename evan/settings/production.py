import logging
import os
import re
from urllib.parse import urlsplit, urlunsplit

import sentry_sdk
from django.core.exceptions import DisallowedHost, ImproperlyConfigured
from sentry_sdk.integrations.django import DjangoIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.redis import RedisIntegration
from sentry_sdk.types import DataCollectionUserOptions

from evan.services.s3 import S3_CLIENT_CONFIG

from .base import *  # noqa


_secret_key = os.environ.get("DJANGO_SECRET_KEY")
if not _secret_key or _secret_key == "DJANGO_SECRET_KEY":
    raise ImproperlyConfigured("DJANGO_SECRET_KEY must be set in production.")
SECRET_KEY = _secret_key

DEBUG = False

_site_host = (os.environ.get("DJANGO_ALLOWED_HOST") or "").strip()
if not _site_host:
    raise ImproperlyConfigured("DJANGO_ALLOWED_HOST must be set in production.")
if any(char in _site_host for char in "*,/:") or any(char.isspace() for char in _site_host):
    raise ImproperlyConfigured(f"DJANGO_ALLOWED_HOST must be a bare hostname (got {_site_host!r}).")
_allowed_hosts = [_site_host]
if nomad_ip := os.environ.get("NOMAD_IP_http"):  # noqa: SIM112 -- Nomad names it after the port label.
    _allowed_hosts.append(nomad_ip)
ALLOWED_HOSTS = tuple(_allowed_hosts)
MEDIA_ROOT = "/storage/media/"

SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SECURE_HSTS_SECONDS = 31536000
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
CSRF_USE_SESSIONS = True
CSRF_TRUSTED_ORIGINS = [f"https://{_site_host}"]


# https://docs.djangoproject.com/en/dev/ref/settings/#storages
# https://django-storages.readthedocs.io/en/latest/

AWS_S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL")
AWS_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY")
AWS_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_KEY")
AWS_STORAGE_BUCKET_NAME = os.environ.get("S3_BUCKET_NAME")
AWS_QUERYSTRING_AUTH = False
AWS_IS_GZIPPED = True
AWS_S3_CLIENT_CONFIG = S3_CLIENT_CONFIG

STORAGES = {
    "default": {
        "BACKEND": "evan.services.s3.S3Storage",
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Offline compression caches file mtimes; keep that cache local so the image
# build never depends on Redis.
COMPRESS_CACHE_BACKEND = "staticfiles"


# https://docs.sentry.io/platforms/python/guides/django/
# https://github.com/getsentry/sentry-python/issues/149#issuecomment-1056642777


def before_send(event, hint):
    """
    Ignore some exceptions.
    """
    if "exc_info" in hint:
        errors_to_ignore = (DisallowedHost,)
        exc_type, exc_value, tb = hint["exc_info"]
        if isinstance(exc_value, errors_to_ignore):
            return None
    return event


# Sentry SDK 3 dropped ``send_default_pii`` and now collects more by default
# (user info, bodies, queue payloads, frame locals). Query strings and cookies
# carry signed tokens and session data, and Huey error events would otherwise
# record task arguments.
# https://docs.sentry.io/platforms/python/migration/2.x-to-3.x/#data-collection
_SENTRY_DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "http_bodies": [],
    "queues": False,
    "database_query_data": False,
    "graphql": {"document": False, "variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    # Name-based filtering would still send locals such as the request repr.
    "stack_frame_variables": False,
    "http_headers": {
        "request": {
            # Substring terms on top of the SDK's built-in credential list.
            "mode": "denylist",
            "terms": ["forwarded", "-ip", "remote-", "via", "-user", "referer"],
        },
    },
    "cookies": {"mode": "off"},
    "url_query_params": {"mode": "off"},
}

sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DJANGO_DSN", None),
    release=os.environ.get("GIT_REV", None),
    environment=os.environ.get("DJANGO_ENV", "production"),
    integrations=[
        DjangoIntegration(),
        RedisIntegration(),
        # SDK 3 logs at ``level`` and above; ``event_level`` stays unset.
        LoggingIntegration(level=logging.WARNING),
    ],
    before_send=before_send,
    traces_sample_rate=0.1,
    data_collection=_SENTRY_DATA_COLLECTION,
)


# https://docs.djangoproject.com/en/dev/topics/cache/

# ``REDIS_URL`` is database-less; each consumer selects its own logical DB,
# so one shared Valkey instance can host several apps. The defaults are the
# DB pair allocated to evan in the shared instance.
_REDIS_URL = (os.environ.get("REDIS_URL") or "").strip()
if not _REDIS_URL:
    raise ImproperlyConfigured("REDIS_URL must be set in production.")
_REDIS_PARTS = urlsplit(_REDIS_URL)
if _REDIS_PARTS.scheme not in {"redis", "rediss"} or not _REDIS_PARTS.netloc:
    raise ImproperlyConfigured("REDIS_URL must be a redis:// or rediss:// URL.")
if _REDIS_PARTS.path not in ("", "/"):
    raise ImproperlyConfigured("REDIS_URL must not include a database path.")


def _redis_db(env_var: str, default: str) -> int:
    """Return the non-negative logical DB number from ``env_var``.

    :param env_var: Name of the environment variable holding the DB number.
    :param default: Value used when the variable is not set.
    :returns: The logical DB number.
    :raises ImproperlyConfigured: When the value is not a non-negative integer.
    """
    value = os.environ.get(env_var, default)
    if not value.isascii() or not value.isdigit():
        raise ImproperlyConfigured(f"{env_var} must be a non-negative integer (got {value!r}).")
    number = int(value)
    if number >= 32:
        raise ImproperlyConfigured(f"{env_var} must be between 0 and 31 (got {number}).")
    return number


_REDIS_CACHE_DB = _redis_db("REDIS_CACHE_DB", "0")
_REDIS_HUEY_DB = _redis_db("REDIS_HUEY_DB", "1")
if _REDIS_CACHE_DB == _REDIS_HUEY_DB:
    raise ImproperlyConfigured("REDIS_CACHE_DB and REDIS_HUEY_DB must differ.")


def _redis_url(db: int) -> str:
    """Return the Redis URL pointing at the given logical DB.

    :param db: Logical DB number.
    :returns: The Redis URL for that DB.
    """
    return urlunsplit(_REDIS_PARTS._replace(path=f"/{db}"))


CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": _redis_url(_REDIS_CACHE_DB),
        "KEY_PREFIX": "evan",
    },
    "staticfiles": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "django-staticfiles",
    },
}

CACHE_MIDDLEWARE_SECONDS = 30
USE_ETAGS = True


# https://docs.djangoproject.com/en/dev/topics/email/

DEFAULT_FROM_EMAIL = "Evan <evan@ugent.be>"
SERVER_EMAIL = "evan@ugent.be"
EMAIL_SUBJECT_PREFIX = "[Evan] "

MAILERS = {
    "default": {
        "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
        "OPTIONS": {
            "host": "smtprelay.ugent.be",
            "port": 25,
        },
    },
}


# https://docs.djangoproject.com/en/dev/topics/logging/
# Django 5.1+ attaches mail_admins to the `django` logger. Point it at the
# console instead: Django no longer mails error logs, and Sentry keeps
# capturing the exceptions (and logs, when enable_logs is on).

LOGGING = {
    "version": 1,
    # Must stay False. True disables pre-existing loggers, so their records
    # never reach Sentry's logging integration or any handler.
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {name} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "level": "ERROR",  # only ERROR records reach stderr
            "formatter": "verbose",
        },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
        # Bots with foreign Host headers: 400, no mail, no console noise.
        "django.security.DisallowedHost": {
            "handlers": ["null"],
            "propagate": False,
        },
    },
}


# https://huey.readthedocs.io/en/latest/django.html

HUEY = {
    "huey_class": "huey.RedisHuey",
    "immediate": False,
    "name": "evan",
    "connection": {
        "url": _redis_url(_REDIS_HUEY_DB),
    },
}


# https://github.com/MrBin99/django-vite

DJANGO_VITE["default"]["dev_mode"] = False  # noqa


def immutable_file_test(path, url):
    # Vite generates files with 8 hash digits
    # Match filename with 8 or 12 hex digits before the extension
    # e.g. app.db8f2edc0c8a.js
    return re.match(r"^.+\.[0-9a-f]{8,12}\..+$", url)


WHITENOISE_IMMUTABLE_FILE_TEST = immutable_file_test
