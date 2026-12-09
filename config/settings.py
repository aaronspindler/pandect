"""Shared Django configuration for local and operator-hosted Pandect."""

import os
from ipaddress import ip_address
from pathlib import Path
from re import fullmatch
from urllib.parse import urlsplit

from django.core.exceptions import ImproperlyConfigured
from django.http.request import split_domain_port

from config.cloudflare_agent import PANDECT_CLOUDFLARE_AGENT as PANDECT_CLOUDFLARE_AGENT
from config.cloudflare_search import (
    PANDECT_CLOUDFLARE_SEARCH as PANDECT_CLOUDFLARE_SEARCH,
)
from config.model_prices import model_prices
from request_activity import capture_enabled

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    raise ImproperlyConfigured("Set DJANGO_SECRET_KEY before starting Pandect.")

DEBUG = os.environ.get("DJANGO_DEBUG", "false").lower() == "true"
APP_VERSION = os.environ.get("APP_VERSION", "dev")
APP_COMMIT_SHA = os.environ.get("APP_COMMIT_SHA", "unknown")
PANDECT_REQUEST_ACTIVITY_ENABLED = capture_enabled()
_airgap = os.environ.get("PANDECT_AIRGAP", "false").strip().lower()
if _airgap not in {"true", "false"}:
    raise ImproperlyConfigured("PANDECT_AIRGAP must be true or false.")
PANDECT_AIRGAP = _airgap == "true"
PANDECT_PUBLIC_ORIGIN = os.environ.get(
    "PANDECT_PUBLIC_ORIGIN", "http://localhost:8000"
).rstrip("/")
try:
    origin = urlsplit(PANDECT_PUBLIC_ORIGIN)
    public_host, _ = split_domain_port(origin.netloc)
    public_port = origin.port
except ValueError as error:
    raise ImproperlyConfigured(
        "PANDECT_PUBLIC_ORIGIN must be an HTTP(S) origin."
    ) from error
if (
    origin.scheme not in {"http", "https"}
    or not public_host
    or origin.username is not None
    or origin.password is not None
    or origin.path
    or origin.query
    or origin.fragment
    or any(character.isspace() for character in PANDECT_PUBLIC_ORIGIN)
):
    raise ImproperlyConfigured("PANDECT_PUBLIC_ORIGIN must be an HTTP(S) origin.")
default_hosts = list(dict.fromkeys([public_host, "localhost", "127.0.0.1", "[::1]"]))
ALLOWED_HOSTS = [
    host.strip()
    for host in (
        os.environ.get("DJANGO_ALLOWED_HOSTS") or ",".join(default_hosts)
    ).split(",")
    if host.strip()
]

INSTALLED_APPS = [
    "django.contrib.postgres",
    "whitenoise.runserver_nostatic",
    "accounts",  # The private admin base template overrides Django's template.
    "accounts.admin_config.PandectAdminConfig",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "cases",
    "core.apps.CoreConfig",
    "people",
    "vehicle",
    "text",
    "image.apps.ImageConfig",
    "audio.apps.AudioConfig",
    "document.apps.DocumentConfig",
    "geo",
    "phone.apps.PhoneConfig",
    "socialmedia",
    "video",
    "marketing",
    "request_activity",
    "ui",
    "allauth",
    "allauth.account",
]
MIDDLEWARE = [
    "config.request_logging.request_logging",
    "config.streaming.AsyncStreamingMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    *(["debug_toolbar.middleware.DebugToolbarMiddleware"] if DEBUG else []),
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "config.access.ProductUploadAccessMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "accounts.middleware.TimezoneMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "config.privacy.PrivatePageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
if DEBUG:
    INSTALLED_APPS.append("debug_toolbar")
    INTERNAL_IPS = ["127.0.0.1", "::1"]
    # Render diagnostics in the current response and omit shared request history.
    DEBUG_TOOLBAR_PANELS = [
        "debug_toolbar.panels.versions.VersionsPanel",
        "debug_toolbar.panels.timer.TimerPanel",
        "config.debug_toolbar.CurrentRequestSQLPanel",
        "debug_toolbar.panels.staticfiles.StaticFilesPanel",
        "debug_toolbar.panels.templates.TemplatesPanel",
    ]
    DEBUG_TOOLBAR_CONFIG = {
        "RENDER_PANELS": True,
        "SHOW_COLLAPSED": True,
        "SHOW_TEMPLATE_CONTEXT": False,
        "TOOLBAR_STORE_CLASS": "config.debug_toolbar.CurrentRequestStore",
        "SHOW_TOOLBAR_CALLBACK": "config.debug_toolbar.show_toolbar",
    }

ROOT_URLCONF = "config.urls"
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "accounts.context_processors.registration",
            ],
        },
    },
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Browser basemap tiles are separate from retained Overpass/geocoding results.
PANDECT_MAP_TILE_URL = os.environ.get("PANDECT_MAP_TILE_URL", "")
_tile_url = urlsplit(PANDECT_MAP_TILE_URL)
if PANDECT_MAP_TILE_URL and (
    _tile_url.scheme != "https"
    or not _tile_url.hostname
    or _tile_url.username is not None
    or _tile_url.password is not None
    or _tile_url.query
    or _tile_url.fragment
    or any(character in _tile_url.netloc for character in " ;'\"<>{}\\\r\n\t")
    or any(PANDECT_MAP_TILE_URL.count(token) != 1 for token in ("{z}", "{x}", "{y}"))
):
    raise ImproperlyConfigured(
        "PANDECT_MAP_TILE_URL must be an HTTPS tile URL with {z}, {x}, and {y}, "
        "without credentials, query, or fragment."
    )
PANDECT_MAP_TILE_ORIGIN = f"https://{_tile_url.netloc}" if PANDECT_MAP_TILE_URL else ""
PANDECT_MAP_TILE_ATTRIBUTION = os.environ.get("PANDECT_MAP_TILE_ATTRIBUTION", "")

# PostgreSQL is also used by Django's test runner. There is no SQLite fallback.
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "pandect"),
        "USER": os.environ.get("POSTGRES_USER", "pandect"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
        "HOST": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "OPTIONS": {"connect_timeout": 5},
    }
}
# Authentication limits must be shared by every web process. The table uses
# Django's upstream cache schema and is created by an accounts migration.
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.db.DatabaseCache",
        "LOCATION": "pandect_authentication_cache",
        "OPTIONS": {"MAX_ENTRIES": 100000},
    }
}
CELERY_BROKER_URL = (
    os.environ.get("PANDECT_CELERY_BROKER_URL") or "redis://127.0.0.1:6379/0"
)
try:
    broker_url = urlsplit(CELERY_BROKER_URL)
    valid_broker = broker_url.scheme in {"redis", "rediss"} and bool(
        broker_url.hostname
    )
except ValueError:
    valid_broker = False
if not valid_broker:
    raise ImproperlyConfigured("Set PANDECT_CELERY_BROKER_URL to a Redis URL.")
CELERY_BROKER_CONNECTION_TIMEOUT = 5
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": 5,
    "socket_timeout": 5,
    # Each ETA message can be reserved for up to 24 hours before execution.
    # The visibility timeout also covers the task's execution time.
    "visibility_timeout": 25 * 3600,
}
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_PUBLISH_RETRY_POLICY = {"max_retries": 1}
CELERY_TASK_SEND_SENT_EVENT = (
    os.environ.get("PANDECT_CELERY_TASK_SEND_SENT_EVENT", "false").lower() == "true"
)
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_TASK_TIME_LIMIT = 1800
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_WORKER_SOFT_SHUTDOWN_TIMEOUT = 10
CELERY_WORKER_ENABLE_SOFT_SHUTDOWN_ON_IDLE = True
CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True
AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": (
            "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"
        )
    },
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
ACCOUNT_LOGIN_METHODS = {"username", "email"}
ACCOUNT_FORMS = {"login": "accounts.forms.PandectLoginForm"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "username*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"
# Use the public protocol for allauth URL generation as well.
ACCOUNT_DEFAULT_HTTP_PROTOCOL = origin.scheme
ACCOUNT_ADAPTER = "accounts.adapter.PandectAccountAdapter"
# allauth merges these actions into its stock authentication budgets.
# Full CSV verification is deliberate work; summaries and progress do not consume it.
ACCOUNT_RATE_LIMITS = {
    "imessage_row_review": "10/m/user,30/m/key",
    "screenshot_import": "10/m/user,30/m/key",
    "invitation_open": "30/m/ip",
}
# Opt in only when the application is reachable through a controlled proxy chain.
try:
    ALLAUTH_TRUSTED_PROXY_COUNT = int(
        os.environ.get("PANDECT_TRUSTED_PROXY_COUNT", "0")
    )
except ValueError as error:
    raise ImproperlyConfigured(
        "PANDECT_TRUSTED_PROXY_COUNT must be a nonnegative integer."
    ) from error
if ALLAUTH_TRUSTED_PROXY_COUNT < 0:
    raise ImproperlyConfigured(
        "PANDECT_TRUSTED_PROXY_COUNT must be a nonnegative integer."
    )
PANDECT_ALLOW_SIGNUPS = (
    os.environ.get("PANDECT_ALLOW_SIGNUPS", "true").lower() == "true"
)
LOGIN_URL = "account_login"
LOGIN_REDIRECT_URL = "cases:case_list"
LOGOUT_REDIRECT_URL = "account_login"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
# Pandect models declare UUID primary keys explicitly. This fallback is for
# Django/allauth internals and automatically generated many-to-many tables.
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

STATIC_URL = "/static/"
STATICFILES_DIRS = []
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
# Private evidence is deliberately outside WhiteNoise's static root.
MEDIA_ROOT = Path(
    os.environ.get("PANDECT_MEDIA_ROOT", str(BASE_DIR / "data" / "media"))
)
PANDECT_MEDIA_BACKEND = os.environ.get("PANDECT_MEDIA_BACKEND", "filesystem")
if PANDECT_AIRGAP and PANDECT_MEDIA_BACKEND != "filesystem":
    raise ImproperlyConfigured("Air-gap mode requires filesystem media storage.")
if PANDECT_MEDIA_BACKEND == "r2":
    r2_credentials = {
        "account_id": os.environ.get("PANDECT_R2_ACCOUNT_ID", ""),
        "bucket_name": os.environ.get("PANDECT_R2_BUCKET", ""),
        "access_key": os.environ.get("PANDECT_R2_ACCESS_KEY_ID", ""),
        "secret_key": os.environ.get("PANDECT_R2_SECRET_ACCESS_KEY", ""),
    }
    if (
        not fullmatch(r"[0-9a-f]{32}", r2_credentials["account_id"])
        or not fullmatch(
            r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", r2_credentials["bucket_name"]
        )
        or any(
            not value or any(character.isspace() for character in value)
            for value in r2_credentials.values()
        )
    ):
        raise ImproperlyConfigured(
            "R2 media requires a valid PANDECT_R2_ACCOUNT_ID, PANDECT_R2_BUCKET, "
            "PANDECT_R2_ACCESS_KEY_ID, and PANDECT_R2_SECRET_ACCESS_KEY."
        )
    STORAGES["default"] = {
        "BACKEND": "core.r2_storage.PrivateR2Storage",
        "OPTIONS": r2_credentials,
    }
elif PANDECT_MEDIA_BACKEND != "filesystem":
    raise ImproperlyConfigured("PANDECT_MEDIA_BACKEND must be filesystem or r2.")

SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
X_FRAME_OPTIONS = "DENY"
# Enable only when a controlled proxy overwrites X-Forwarded-Proto and the
# application port cannot be reached directly by untrusted clients.
SECURE_PROXY_SSL_HEADER = (
    ("HTTP_X_FORWARDED_PROTO", "https")
    if os.environ.get("DJANGO_TRUST_PROXY_HEADERS", "false").lower() == "true"
    else None
)
SECURE_SSL_REDIRECT = (
    os.environ.get("DJANGO_SECURE_SSL_REDIRECT", "false").lower() == "true"
)
SECURE_REDIRECT_EXEMPT = [r"^health/$"]
SECURE_HSTS_SECONDS = int(
    os.environ.get("DJANGO_SECURE_HSTS_SECONDS")
    or ("86400" if origin.scheme == "https" else "0")
)
if SECURE_HSTS_SECONDS < 0:
    raise ImproperlyConfigured("DJANGO_SECURE_HSTS_SECONDS must not be negative.")
CSRF_TRUSTED_ORIGINS = [
    value.strip()
    for value in (
        os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS") or PANDECT_PUBLIC_ORIGIN
    ).split(",")
    if value.strip()
]


# Product policy lives in code; deployment-specific connections stay in the environment.
PANDECT_MAX_FILE_BYTES = 1024 * 1024 * 1024
PANDECT_MAX_TEXT_BYTES = 10 * 1024 * 1024
PANDECT_MAX_BATCH_FILES = 100
PANDECT_MAX_SCREENSHOT_FILES = 8
PANDECT_MAX_SCREENSHOT_FILE_BYTES = 8 * 1024 * 1024
PANDECT_MAX_SCREENSHOT_BATCH_BYTES = 32 * 1024 * 1024
PANDECT_CASE_TRANSFER_ENABLED = (
    os.environ.get("PANDECT_CASE_TRANSFER_ENABLED", "").lower() == "true"
)
PANDECT_CASE_TRANSFER_IDENTITY_KEY = os.environ.get(
    "PANDECT_CASE_TRANSFER_IDENTITY_KEY", ""
)
PANDECT_CASE_TRANSFER_TRUSTED_SHA256 = frozenset(
    value.strip().lower()
    for value in os.environ.get("PANDECT_CASE_TRANSFER_TRUSTED_SHA256", "").split(",")
    if value.strip()
)
if any(
    not fullmatch(r"[0-9a-f]{64}", value)
    for value in PANDECT_CASE_TRANSFER_TRUSTED_SHA256
):
    raise ImproperlyConfigured("Set valid SHA-256 hashes for trusted case packages.")
PANDECT_CASE_TRANSFER_MAX_BYTES = int(
    os.environ.get("PANDECT_CASE_TRANSFER_MAX_BYTES", str(64 * 1024 * 1024))
)
PANDECT_CASE_TRANSFER_STORAGE_BYTES = int(
    os.environ.get("PANDECT_CASE_TRANSFER_STORAGE_BYTES", str(1024 * 1024 * 1024))
)
if not (
    0 < PANDECT_CASE_TRANSFER_MAX_BYTES <= PANDECT_MAX_FILE_BYTES
    and PANDECT_CASE_TRANSFER_STORAGE_BYTES >= PANDECT_CASE_TRANSFER_MAX_BYTES * 4
):
    raise ImproperlyConfigured("Set consistent case transfer byte limits.")
PANDECT_INVITATION_DAYS = 7
FILE_UPLOAD_HANDLERS = [
    "core.evidence.uploads.LimitedUploadHandler",
    "django.core.files.uploadhandler.MemoryFileUploadHandler",
    "django.core.files.uploadhandler.TemporaryFileUploadHandler",
]
DATA_UPLOAD_MAX_MEMORY_SIZE = max(2 * 1024 * 1024, PANDECT_MAX_TEXT_BYTES + 65536)
# Let the screenshot handler reject the first extra part with a form error.
DATA_UPLOAD_MAX_NUMBER_FILES = PANDECT_MAX_SCREENSHOT_FILES + 1
FILE_UPLOAD_PERMISSIONS = 0o600
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "private_console": {
            "format": (
                "%(asctime)s %(levelname)s %(name)s pid=%(process)d "
                "request_id=%(request_id)s %(message)s"
            ),
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        }
    },
    "filters": {"private": {"()": "config.privacy.PrivateLogFilter"}},
    "handlers": {
        "private_console": {
            "class": "logging.StreamHandler",
            "filters": ["private"],
            "formatter": "private_console",
        }
    },
    "loggers": {
        "django.server": {
            "handlers": ["private_console"],
            "level": "WARNING",
            "propagate": False,
        },
        "django": {
            "handlers": ["private_console"],
            "level": "INFO",
            "propagate": False,
        },
        "core": {
            "handlers": ["private_console"],
            "level": "WARNING",
            "propagate": False,
        },
        "core.task_delivery": {"level": "INFO"},
        "core.background": {"level": "INFO"},
        "core.storage": {"level": "INFO"},
        "pandect": {
            "handlers": ["private_console"],
            "level": "INFO",
            "propagate": False,
        },
        "celery": {
            "handlers": ["private_console"],
            "level": "INFO",
            "propagate": False,
        },
        # Pandect's completion records include the delivery and domain IDs.
        "celery.app.trace": {"level": "WARNING"},
        "kombu": {
            "handlers": ["private_console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}

sender_domain = origin.hostname
try:
    ip_address(sender_domain)
except ValueError:
    if sender_domain.endswith(".localhost"):
        sender_domain = "localhost"
else:
    sender_domain = "localhost"
DEFAULT_FROM_EMAIL = (
    os.environ.get("DJANGO_DEFAULT_FROM_EMAIL") or f"pandect@{sender_domain}"
)
if PANDECT_AIRGAP:
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.filebased.EmailBackend",
            "OPTIONS": {"file_path": MEDIA_ROOT.parent / "mail"},
        }
    }
elif DEBUG:
    MAILERS = {"default": {"BACKEND": "django.core.mail.backends.console.EmailBackend"}}
else:
    smtp_security = os.environ.get("DJANGO_EMAIL_SECURITY", "starttls")
    if smtp_security not in {"starttls", "implicit-tls"}:
        raise ImproperlyConfigured(
            "DJANGO_EMAIL_SECURITY must be starttls or implicit-tls."
        )
    smtp_port = os.environ.get("DJANGO_EMAIL_PORT")
    MAILERS = {
        "default": {
            "BACKEND": "django.core.mail.backends.smtp.EmailBackend",
            "OPTIONS": {
                "host": os.environ.get("DJANGO_EMAIL_HOST", "localhost"),
                "port": int(smtp_port) if smtp_port else None,
                "username": os.environ.get("DJANGO_EMAIL_HOST_USER", ""),
                "password": os.environ.get("DJANGO_EMAIL_HOST_PASSWORD", ""),
                "use_tls": smtp_security == "starttls",
                "use_ssl": smtp_security == "implicit-tls",
                "timeout": 10,
            },
        }
    }

PANDECT_AI_PRICES_USD_PER_MILLION = model_prices()
PANDECT_AI_GATEWAY = {
    "account": os.environ.get("PANDECT_AI_ACCOUNT_ID", ""),
    "gateway": os.environ.get("PANDECT_AI_GATEWAY_ID", ""),
    "gateway_token": os.environ.get("PANDECT_AI_GATEWAY_TOKEN", ""),
    "workers_token": os.environ.get("PANDECT_AI_WORKERS_TOKEN", ""),
    "unified_billing": os.environ.get("PANDECT_AI_UNIFIED_BILLING", "false").lower()
    == "true",
    "stored_key_providers": tuple(
        name.strip()
        for name in os.environ.get("PANDECT_AI_STORED_KEY_PROVIDERS", "").split(",")
        if name.strip()
    ),
    "text_provider": os.environ.get("PANDECT_AI_TEXT_PROVIDER") or "workers-ai",
    "openai_key_alias": os.environ.get("PANDECT_AI_OPENAI_KEY_ALIAS", "default"),
    "models": {
        "text": os.environ.get("PANDECT_AI_TEXT_MODEL", "auto"),
        "vision": os.environ.get("PANDECT_AI_VISION_MODEL") or "gpt-4.1-mini",
        "transcription": os.environ.get(
            "PANDECT_AI_TRANSCRIPTION_MODEL", "@cf/openai/whisper-large-v3-turbo"
        ),
    },
    "model_choices": {
        purpose: tuple(
            model.strip()
            for model in os.environ.get(variable, "").split(",")
            if model.strip()
        )
        for purpose, variable in (
            ("text", "PANDECT_AI_TEXT_MODEL_CHOICES"),
            ("transcription", "PANDECT_AI_TRANSCRIPTION_MODEL_CHOICES"),
        )
    },
    "timeout": 60,
    "max_request_bytes": 8 * 1024 * 1024,
    "max_response_bytes": 2 * 1024 * 1024,
}
PANDECT_ANALYSIS_MAX_SOURCES = 500
PANDECT_ANALYSIS_MAX_BYTES = 16 * 1024 * 1024
PANDECT_ANALYSIS_MAX_TEXT = 2 * 1024 * 1024
PANDECT_GEOCODER_URL = os.environ.get("PANDECT_GEOCODER_URL", "")
PANDECT_GEOCODER_LOCAL = (
    os.environ.get("PANDECT_GEOCODER_LOCAL", "false").lower() == "true"
)
PANDECT_GEOCODER_NAME = os.environ.get("PANDECT_GEOCODER_NAME", "")
PANDECT_GEOCODER_VERSION = os.environ.get("PANDECT_GEOCODER_VERSION", "")
PANDECT_GEOCODER_ATTRIBUTION = os.environ.get("PANDECT_GEOCODER_ATTRIBUTION", "")
PANDECT_GEOCODER_USER_AGENT = os.environ.get(
    "PANDECT_GEOCODER_USER_AGENT", "Pandect/0.1"
)

PANDECT_GEOCODER_TIMEOUT = 10
PANDECT_ADDRESS_REGISTER_PATH = os.environ.get("PANDECT_ADDRESS_REGISTER_PATH", "")

# Reference context is a separate configured lookup, not an inference endpoint.
PANDECT_MAP_CONTEXT_URL = os.environ.get("PANDECT_MAP_CONTEXT_URL", "")
PANDECT_MAP_CONTEXT_LOCAL = (
    os.environ.get("PANDECT_MAP_CONTEXT_LOCAL", "false").lower() == "true"
)
PANDECT_MAP_CONTEXT_NAME = os.environ.get("PANDECT_MAP_CONTEXT_NAME", "")
PANDECT_MAP_CONTEXT_VERSION = os.environ.get("PANDECT_MAP_CONTEXT_VERSION", "")
PANDECT_MAP_CONTEXT_ATTRIBUTION = os.environ.get("PANDECT_MAP_CONTEXT_ATTRIBUTION", "")
PANDECT_MAP_CONTEXT_USER_AGENT = os.environ.get(
    "PANDECT_MAP_CONTEXT_USER_AGENT", "Pandect/0.1"
)
PANDECT_MAP_CONTEXT_TIMEOUT = 10
PANDECT_MAP_CONTEXT_HISTORY_START = os.environ.get(
    "PANDECT_MAP_CONTEXT_HISTORY_START", ""
)
