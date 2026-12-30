"""Unit tests for the Sentry SDK configuration in itassets.settings.

Covers:
- the ``sentry_excluded_exceptions`` event filter installed via ``before_send``;
- the conditional initialisation of the Sentry SDK, which must only occur when
  both SENTRY_DSN and SENTRY_ENVIRONMENT are configured. Because the SDK is
  initialised at settings-import time, these tests spawn subprocesses that
  import itassets.settings with a controlled environment.
"""

import json
import os
import subprocess
import sys

from django.core.exceptions import DisallowedHost
from django.db.utils import OperationalError
from django.test import SimpleTestCase
from psycopg.errors import FdwUnableToCreateExecution, FdwUnableToCreateReply
from redis.exceptions import ConnectionError, TimeoutError

from itassets import settings as itassets_settings

# Executed in a subprocess with a controlled environment. Prints a JSON blob
# describing the resulting Sentry client state to stdout for the tests to parse.
SUBPROCESS_CODE = """
import importlib
import json

import sentry_sdk

importlib.import_module("itassets.settings")
client = sentry_sdk.get_client()
print(json.dumps({
    "is_active": client.is_active(),
    "dsn": client.dsn,
    "environment": client.options.get("environment"),
    "release": client.options.get("release"),
    "before_send": client.options.get("before_send") is not None,
}))
"""


class SentryExcludedExceptionsTestCase(SimpleTestCase):
    """Test the before_send filter that excludes operational exceptions."""

    event = {"message": "test event"}

    def _hint_with_exc_info(self, exc_class):
        try:
            raise exc_class("test exception")
        except exc_class:
            return {"exc_info": sys.exc_info()}

    def test_no_exc_info_returns_event_unchanged(self):
        """Events without exc_info in the hint are passed through unchanged."""
        result = itassets_settings.sentry_excluded_exceptions(self.event, {})
        self.assertIs(result, self.event)

    def test_excluded_exception_classes_are_filtered(self):
        """Each configured exception class causes the event to be dropped (None)."""
        excluded_classes = [
            DisallowedHost,
            OperationalError,
            ConnectionError,  # redis.exceptions.ConnectionError
            TimeoutError,  # redis.exceptions.TimeoutError
            FdwUnableToCreateExecution,
            FdwUnableToCreateReply,
        ]
        for exc_class in excluded_classes:
            with self.subTest(exception=exc_class.__name__):
                hint = self._hint_with_exc_info(exc_class)
                result = itassets_settings.sentry_excluded_exceptions(self.event, hint)
                self.assertIsNone(result)

    def test_unlisted_exception_is_not_filtered(self):
        """Exception classes not in the exclusion list pass through unchanged."""
        hint = self._hint_with_exc_info(ValueError)
        result = itassets_settings.sentry_excluded_exceptions(self.event, hint)
        self.assertIs(result, self.event)


class SentryInitGatingTestCase(SimpleTestCase):
    """Test that sentry_sdk.init() only runs when SENTRY_DSN and SENTRY_ENVIRONMENT are both set."""

    def _import_settings_in_subprocess(self, sentry_dsn, sentry_environment):
        env = os.environ.copy()
        # Neutralise any SENTRY_* values sourced from the shell or .env.
        env.pop("SENTRY_DSN", None)
        env.pop("SENTRY_ENVIRONMENT", None)
        if sentry_dsn is not None:
            env["SENTRY_DSN"] = sentry_dsn
        if sentry_environment is not None:
            env["SENTRY_ENVIRONMENT"] = sentry_environment
        env.setdefault("DATABASE_URL", "postgis://user:password@localhost:5432/itassets")
        result = subprocess.run(
            [sys.executable, "-c", SUBPROCESS_CODE],
            capture_output=True,
            text=True,
            env=env,
            cwd=itassets_settings.BASE_DIR,
            timeout=60,
        )
        self.assertEqual(
            result.returncode,
            0,
            f"Subprocess failed:\nstdout: {result.stdout}\nstderr: {result.stderr}",
        )
        return json.loads(result.stdout)

    def test_dsn_and_environment_configured(self):
        """The SDK is initialised when both SENTRY_DSN and SENTRY_ENVIRONMENT are set."""
        data = self._import_settings_in_subprocess("https://key@example.com/1", "test")
        self.assertTrue(data["is_active"])
        self.assertEqual(data["dsn"], "https://key@example.com/1")
        self.assertEqual(data["environment"], "test")
        # The client is configured with the project release and the exclusion filter.
        self.assertEqual(data["release"], itassets_settings.VERSION_NO)
        self.assertTrue(data["before_send"])

    def test_dsn_only(self):
        """The SDK is not initialised when SENTRY_ENVIRONMENT is missing."""
        data = self._import_settings_in_subprocess("https://key@example.com/1", None)
        self.assertFalse(data["is_active"])
        self.assertIsNone(data["dsn"])

    def test_environment_only(self):
        """The SDK is not initialised when SENTRY_DSN is missing."""
        data = self._import_settings_in_subprocess(None, "test")
        self.assertFalse(data["is_active"])
        self.assertIsNone(data["dsn"])

    def test_neither_configured(self):
        """The SDK is not initialised when neither variable is set."""
        data = self._import_settings_in_subprocess(None, None)
        self.assertFalse(data["is_active"])
        self.assertIsNone(data["dsn"])
