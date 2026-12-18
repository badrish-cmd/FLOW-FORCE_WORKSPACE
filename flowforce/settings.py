"""
Django settings for flowforce project.
"""

from decimal import Decimal
from pathlib import Path
import os
from dotenv import load_dotenv

# --------------------------------------------------
# BASE DIRECTORY
# --------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent.parent

# Load environment variables from .env file if it exists
load_dotenv(os.path.join(BASE_DIR, '.env'))

# --------------------------------------------------
# SECURITY
# --------------------------------------------------

SECRET_KEY = os.getenv('SECRET_KEY', 'django-insecure-your-secret-key-change-in-production')

DEBUG = os.getenv('DEBUG', 'True') == 'True'

allowed_hosts_env = os.getenv('ALLOWED_HOSTS')
if allowed_hosts_env:
    ALLOWED_HOSTS = [host.strip() for host in allowed_hosts_env.split(',') if host.strip()]
elif DEBUG:
    ALLOWED_HOSTS = ['*']
else:
    ALLOWED_HOSTS = ['flowforceworkspace.cloud', 'www.flowforceworkspace.cloud', 'localhost', '127.0.0.1']

# Python 3.14 compatibility shim for Django 4.2 BaseContext.__copy__
import sys
if sys.version_info >= (3, 14):
    from django.template.context import BaseContext
    def _compat_base_context_copy(self):
        duplicate = object.__new__(self.__class__)
        duplicate.dicts = self.dicts[:]
        return duplicate
    BaseContext.__copy__ = _compat_base_context_copy

# --------------------------------------------------
# APPLICATIONS
# --------------------------------------------------

INSTALLED_APPS = [
    'daphne',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',

    # Third Party Apps
    'channels',
    'rest_framework',

    # Local Apps
    'auth_app',
    'employee_management',
    'drawing_library',
    'tables',
    'tasks',
    'vendor_quotes',
    'vendor_enquiries',
    'sales_followup',
    'work_orders',
    'tickets',
]

# --------------------------------------------------
# MIDDLEWARE
# --------------------------------------------------

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'auth_app.middleware.DeviceGatekeeperMiddleware',
]

# Allow same-origin iframe embedding for clean in-browser PDF previews
X_FRAME_OPTIONS = 'SAMEORIGIN'

# --------------------------------------------------
# URLS
# --------------------------------------------------

ROOT_URLCONF = 'flowforce.urls'

# --------------------------------------------------
# TEMPLATES
# --------------------------------------------------

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',

        'DIRS': [
            os.path.join(BASE_DIR, 'templates')
        ],

        'APP_DIRS': True,

        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'tasks.context_processors.global_context',
                'drawing_library.context_processors.drawing_library_context',
                'vendor_quotes.context_processors.vendor_quotes',
                'vendor_enquiries.context_processors.vendor_enquiries',
                'sales_followup.context_processors.sales_followup',
                'work_orders.context_processors.work_orders',
                'tickets.context_processors.tickets_context',
            ],
        },
    },
]

# --------------------------------------------------
# WSGI & ASGI
# --------------------------------------------------

WSGI_APPLICATION = 'flowforce.wsgi.application'
ASGI_APPLICATION = 'flowforce.asgi.application'

# --------------------------------------------------
# DATABASE
# --------------------------------------------------

DB_NAME = os.getenv("DB_NAME")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")

if DB_NAME:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.postgresql',
            'NAME': DB_NAME,
            'USER': DB_USER,
            'PASSWORD': DB_PASSWORD,
            'HOST': DB_HOST,
            'PORT': DB_PORT,
            'CONN_MAX_AGE': 600,
        }
    }
else:
    DATABASES = {
        'default': {
            'ENGINE': 'django.db.backends.sqlite3',
            'NAME': BASE_DIR / 'db.sqlite3',
            'OPTIONS': {
                'timeout': 30,
            }
        }
    }

# --------------------------------------------------
# CACHES
# --------------------------------------------------

def get_cache_config(cache_url=None, debug=True, is_testing=False):
    """
    Returns the cache configuration dictionary.
    - Production (or explicit CACHE_URL): Uses shared RedisCache backend (DB 1 by default).
    - Local / Testing (when CACHE_URL is not set): Falls back to LocMemCache so that
      developers on local machines (e.g. Windows) and test suites do not require a live Redis instance.
    """
    if cache_url:
        return {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': cache_url,
                'KEY_PREFIX': 'flowforce',
                'TIMEOUT': 86400,
            }
        }
    if not debug and not is_testing:
        return {
            'default': {
                'BACKEND': 'django.core.cache.backends.redis.RedisCache',
                'LOCATION': 'redis://127.0.0.1:6379/1',
                'KEY_PREFIX': 'flowforce',
                'TIMEOUT': 86400,
            }
        }
    return {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'flowforce-cache',
            'TIMEOUT': 86400,
        }
    }


CACHE_URL = os.getenv('CACHE_URL')
IS_TESTING = 'test' in sys.argv
CACHES = get_cache_config(cache_url=CACHE_URL, debug=DEBUG, is_testing=IS_TESTING)

# --------------------------------------------------
# CUSTOM USER MODEL
# --------------------------------------------------

AUTH_USER_MODEL = 'auth_app.EmployeeUser'

# --------------------------------------------------
# PASSWORD VALIDATION
# --------------------------------------------------

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME':
        'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME':
        'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]

# --------------------------------------------------
# INTERNATIONALIZATION
# --------------------------------------------------

LANGUAGE_CODE = 'en-us'

TIME_ZONE = 'Asia/Kolkata'

USE_I18N = True

USE_TZ = True

# --------------------------------------------------
# STATIC FILES
# --------------------------------------------------

STATIC_URL = '/static/'

STATICFILES_DIRS = [
    os.path.join(BASE_DIR, 'static')
]

STATIC_ROOT = os.path.join(
    BASE_DIR,
    'staticfiles'
)

# --------------------------------------------------
# MEDIA FILES
# --------------------------------------------------

MEDIA_URL = '/media/'

MEDIA_ROOT = os.path.join(
    BASE_DIR,
    'media'
)

# --------------------------------------------------
# DEFAULT PK
# --------------------------------------------------

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# --------------------------------------------------
CSRF_TRUSTED_ORIGINS = [
    'http://localhost:8000',
    'http://127.0.0.1:8000',
    'https://flowforceworkspace.cloud',
    'https://www.flowforceworkspace.cloud',
]

# --------------------------------------------------
# FILE UPLOAD LIMITS
# --------------------------------------------------
# Allow large CAD drawings (DWG, DXF, ZWCAD) and high-resolution PDFs up to 500MB
DATA_UPLOAD_MAX_MEMORY_SIZE = 524288000  # 500 MB
FILE_UPLOAD_MAX_MEMORY_SIZE = 524288000  # 500 MB
DATA_UPLOAD_MAX_NUMBER_FIELDS = 10000

SITE_URL = os.getenv('SITE_URL', 'https://flowforceworkspace.cloud')

# Vendor Enquiry Tracker emails (comma separated)
VENDOR_ENQUIRY_UPLOAD_EMAILS = [e.strip() for e in os.getenv('VENDOR_ENQUIRY_UPLOAD_EMAILS', 'umapathi@flow-force.com').split(',') if e.strip()]
WORK_ORDER_COPY_EMAILS = [e.strip() for e in os.getenv('WORK_ORDER_COPY_EMAILS', 'esthie.engela@flow-force.com').split(',') if e.strip()]

# Sales Follow-up: Zoho CRM deals created on/after this date are pulled every day at 07:00 (FFI only)
SALES_FOLLOWUP_DEALS_FROM = os.getenv('SALES_FOLLOWUP_DEALS_FROM', '2026-01-01')
SALES_FOLLOWUP_CRM_COMPANIES = ['FFI', 'FFE']
# Who to chase: quote not made yet / deal owned by "Marketing" (quote made -> the deal owner)
SALES_FOLLOWUP_NO_QUOTE_CONTACTS = ['Uma sir', 'Priyanka']
SALES_FOLLOWUP_MARKETING_CONTACTS = ['Adhika', 'Linda', 'Uma sir']  # info@flow-force.com, mktg@flow-force.com
WORK_ORDER_FFE_ADDRESS = os.getenv('WORK_ORDER_FFE_ADDRESS', 'The Kensington Office Tower Unit C2, 3rd Floor, Jl. Boulevard Raya No.1, Kelapa Gading - 14240, Indonesia')
WORK_ORDER_TICK_EMAILS = [e.strip() for e in os.getenv('WORK_ORDER_TICK_EMAILS', 'automation@flow-force.com,operations@flow-force.com').split(',') if e.strip()]
VENDOR_ENQUIRY_REMARK_EMAILS = [e.strip() for e in os.getenv('VENDOR_ENQUIRY_REMARK_EMAILS', 'automation@flow-force.com').split(',') if e.strip()]
VENDOR_QUOTE_APPROVED_EXTRA_EMAILS = [e.strip() for e in os.getenv('VENDOR_QUOTE_APPROVED_EXTRA_EMAILS', 'sourcing@flow-force.com,automation@flow-force.com').split(',') if e.strip()]

# --------------------------------------------------
# VENDOR QUOTES -> ZOHO BOOKS
# --------------------------------------------------
# Roles that can approve vendor quotes (members of the "Quote Approvers" group can too).
VENDOR_QUOTE_APPROVER_ROLES = [r.strip() for r in os.getenv('VENDOR_QUOTE_APPROVER_ROLES', 'SUPER_ADMIN').split(',') if r.strip()]
ZOHO_CLIENT_ID = os.getenv('ZOHO_CLIENT_ID', '')
ZOHO_CLIENT_SECRET = os.getenv('ZOHO_CLIENT_SECRET', '')
ZOHO_ACCOUNTS_URL = os.getenv('ZOHO_ACCOUNTS_URL', 'https://accounts.zoho.com')
ZOHO_ORG_ID = os.getenv('ZOHO_ORG_ID', '741367552')
ZOHO_REDIRECT_URI = os.getenv('ZOHO_REDIRECT_URI', SITE_URL.rstrip('/') + '/vendor-quotes/zoho/callback/')

# Google Gemini (AI Vendor Quote Reading)
GEMINI_API_KEY = os.getenv('GEMINI_API_KEY', '')
GEMINI_MODEL = os.getenv('GEMINI_MODEL', 'gemini-2.5-flash')
# Gemini pricing (USD per 1,000,000 tokens) - must be set from Google's current Gemini pricing page for the active GEMINI_MODEL
GEMINI_PRICE_INPUT_PER_M = Decimal(os.getenv('GEMINI_PRICE_INPUT_PER_M', '0'))
GEMINI_PRICE_OUTPUT_PER_M = Decimal(os.getenv('GEMINI_PRICE_OUTPUT_PER_M', '0'))
AI_USD_TO_IDR = Decimal(os.getenv('AI_USD_TO_IDR', '16000'))
AI_MONTHLY_BUDGET_USD = Decimal(os.getenv('AI_MONTHLY_BUDGET_USD', '0'))
AI_BLOCK_OVER_BUDGET = os.getenv('AI_BLOCK_OVER_BUDGET', 'False').lower() in ('true', '1', 'yes')

# --------------------------------------------------
# SYNOLOGY NAS & TICKETS MODULE
# --------------------------------------------------
SYNOLOGY_URL = os.getenv('SYNOLOGY_URL', '').rstrip('/')
SYNOLOGY_USER = os.getenv('SYNOLOGY_USER', '')
SYNOLOGY_PASSWORD = os.getenv('SYNOLOGY_PASSWORD', '')
SYNOLOGY_ROOT = os.getenv('SYNOLOGY_ROOT', '/FF-Jobs')
SYNOLOGY_VERIFY_SSL = os.getenv('SYNOLOGY_VERIFY_SSL', 'True').lower() in ('true', '1', 'yes')
TICKETS_MAX_UPLOAD_MB = int(os.getenv('TICKETS_MAX_UPLOAD_MB', 5120))
TICKETS_NAS_SCAN_MINUTES = int(os.getenv('TICKETS_NAS_SCAN_MINUTES', 15))

# --------------------------------------------------
# LOGIN SETTINGS
# --------------------------------------------------

LOGIN_URL = '/login/'

LOGIN_REDIRECT_URL = '/'

LOGOUT_REDIRECT_URL = '/login/'

# SESSION SETTINGS
# Keep sessions active for 10 years (forever until logged out) by default, or configurable via env
SESSION_COOKIE_AGE = int(os.getenv('SESSION_COOKIE_AGE', 10 * 365 * 24 * 60 * 60))
SESSION_EXPIRE_AT_BROWSER_CLOSE = False
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = False

# Cookie & Transport Security
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
else:
    SESSION_COOKIE_SECURE = False
    CSRF_COOKIE_SECURE = False

# EMAIL CONFIGURATION

EMAIL_BACKEND = os.getenv('EMAIL_BACKEND', 'django.core.mail.backends.smtp.EmailBackend')

EMAIL_HOST = os.getenv('EMAIL_HOST', 'smtp.gmail.com')
EMAIL_PORT = int(os.getenv('EMAIL_PORT', 587))

EMAIL_USE_TLS = os.getenv('EMAIL_USE_TLS', 'True') == 'True'

EMAIL_HOST_USER = os.getenv('EMAIL_HOST_USER', '')
EMAIL_HOST_PASSWORD = os.getenv('EMAIL_HOST_PASSWORD', '')

# All workspace emails (task mails, alerts, escalations, OTP) are sent from this no-reply address.
DEFAULT_FROM_EMAIL = os.getenv(
    'DEFAULT_FROM_EMAIL',
    'Flow-Force Workspace <noreply@flowforceworkspace.cloud>'
)
SERVER_EMAIL = DEFAULT_FROM_EMAIL

# CELERY SETTINGS
from celery.schedules import crontab

import sys
CELERY_TASK_ALWAYS_EAGER = os.getenv('CELERY_TASK_ALWAYS_EAGER', 'False') == 'True' or 'test' in sys.argv
CELERY_BROKER_URL = 'redis://localhost:6379/0'
CELERY_RESULT_BACKEND = 'redis://localhost:6379/0'
CELERY_ACCEPT_CONTENT = ['json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_TIMEZONE = 'Asia/Kolkata'
CELERY_BEAT_SCHEDULE = {
    'send-daily-alert-mails': {
        'task': 'tasks.tasks.send_daily_alert_mails',
        'schedule': crontab(hour=9, minute=0),  # 09:00 AM daily (IST)
    },
    'check-overdue-escalations': {
        'task': 'tasks.tasks.check_overdue_escalations',
        'schedule': crontab(hour=9, minute=0),  # 09:00 AM daily (IST)
    },
    'retry-failed-emails': {
        'task': 'tasks.tasks.retry_failed_emails',
        'schedule': crontab(minute=0),  # Every hour
    },
    'retry-pending-ticket-files': {
        'task': 'tickets.tasks.retry_pending_synology_uploads',
        'schedule': crontab(minute='*/10'),  # Every 10 minutes
    },
    'retry-pending-site-visit-files': {
        'task': 'tables.tasks.retry_pending_cell_files',
        'schedule': crontab(minute='*/10'),  # Every 10 minutes
    },
    'scan-synology-ticket-folders': {
        'task': 'tickets.tasks.scan_synology_ticket_folders',
        'schedule': crontab(minute=f'*/{TICKETS_NAS_SCAN_MINUTES}'),  # Every N minutes
    },
    'sales-followup-crm-pull': {
        'task': 'sales_followup.tasks.pull_crm_deals',
        'schedule': crontab(hour=6, minute=0),  # 06:00 IST = 07:30 Jakarta, before the 8 AM reminders
    },
    'sales-followup-activity-sync': {
        'task': 'sales_followup.tasks.sync_activity_tables',
        'schedule': crontab(minute='*/15'),
    },
    'sales-followup-daily-reminders': {
        'task': 'sales_followup.tasks.send_daily_sales_reminders',
        'schedule': crontab(hour=6, minute=30, day_of_week='mon-fri'),  # 08:00 Jakarta
    },
    'sales-followup-weekly-report': {
        'task': 'sales_followup.tasks.send_weekly_sales_report',
        'schedule': crontab(hour=15, minute=30, day_of_week='fri'),  # 17:00 Jakarta
    },
    'work-orders-overdue-alerts': {
        'task': 'work_orders.tasks.send_overdue_alerts',
        'schedule': crontab(hour=9, minute=5),  # 09:05 AM daily
    },
    'check-expiring-warranties-daily': {
        'task': 'tickets.tasks.check_expiring_warranties_daily',
        'schedule': crontab(hour=9, minute=0),  # 09:00 AM daily
    },
}

# --------------------------------------------------
# CHANNELS (WEBSOCKET / REAL-TIME)
# --------------------------------------------------

CHANNELS_REDIS_URL = os.getenv('CHANNELS_REDIS_URL', 'redis://127.0.0.1:6379/2')

CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels_redis.core.RedisChannelLayer',
        'CONFIG': {
            'hosts': [CHANNELS_REDIS_URL],
        },
    },
}

# --------------------------------------------------
# SQLITE WAL MODE CONCURRENCY OPTIMIZATION
# --------------------------------------------------
from django.db.backends.signals import connection_created
from django.dispatch import receiver

@receiver(connection_created)
def configure_sqlite(sender, connection, **kwargs):
    if connection.vendor == 'sqlite':
        cursor = connection.cursor()
        cursor.execute('PRAGMA journal_mode=WAL;')
        cursor.execute('PRAGMA synchronous=NORMAL;')
        cursor.execute('PRAGMA busy_timeout=10000;')  # 10s busy timeout

# --------------------------------------------------
# DEVICE AUTHORIZATION & ACCESS RESTRICTION SYSTEM
# --------------------------------------------------
# Operational mode: 'ENFORCE' | 'LOG_ONLY' / 'SOFT' | 'DISABLED'
DEVICE_RESTRICTION_MODE = os.getenv('DEVICE_RESTRICTION_MODE', 'ENFORCE')
DEVICE_COOKIE_NAME = 'ff_device_token'
DEVICE_PENDING_COOKIE_NAME = 'ff_pending_device_token'
DEVICE_COOKIE_AGE = int(os.getenv('DEVICE_COOKIE_AGE', 365 * 24 * 60 * 60))  # 1 year
DEVICE_BYPASS_TOKEN = os.getenv('DEVICE_BYPASS_TOKEN', None)
DEVICE_TRUSTED_IPS = os.getenv('DEVICE_TRUSTED_IPS', '')
DEVICE_RESTRICTION_TESTING = False




# Bootstrap uses "danger" for errors; Django's default tag is "error".
from django.contrib.messages import constants as message_constants
MESSAGE_TAGS = {message_constants.ERROR: 'danger'}
