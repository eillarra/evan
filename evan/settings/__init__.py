# flake8: noqa

import os

from django.core.exceptions import ImproperlyConfigured

# Dispatch to the environment-specific settings module only when the package itself
# is the settings module (manage.py / wsgi.py default to "evan.settings"). When a
# specific module is requested (e.g. DJANGO_SETTINGS_MODULE=evan.settings.test), stay
# inert so that importing the package does not eagerly load a different environment.

settings_module = os.environ.get("DJANGO_SETTINGS_MODULE", "")

if settings_module in ("", "evan.settings"):
    env = os.environ.get("DJANGO_ENV", "development")

    if env in {"production", "staging", "tst"}:
        # `tst` is the Nomad test cluster; `staging` is a legacy alias.
        from .production import *
    elif env == "test":
        from .test import *
    elif env == "development":
        from .development import *
    else:
        raise ImproperlyConfigured(f"Unknown DJANGO_ENV {env!r}.")
