"""
Test-only settings (Stage 9, commit 0).
Production settings are untouched. Run the suite with:
    DEBUG=True python manage.py test --settings=rhimsbackend.settings_test --noinput
"""
from .settings import *  # noqa: F401,F403

# Fast password hashing so tests that create many users do not spend their time in PBKDF2.
PASSWORD_HASHERS = ['django.contrib.auth.hashers.MD5PasswordHasher']
