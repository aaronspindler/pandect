import os
import runpy
from pathlib import Path
from unittest.mock import patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase

R2_ENV = {
    "PANDECT_MEDIA_BACKEND": "r2",
    "PANDECT_R2_ACCOUNT_ID": "a" * 32,
    "PANDECT_R2_BUCKET": "openpandect",
    "PANDECT_R2_ACCESS_KEY_ID": "synthetic-access-key",
    "PANDECT_R2_SECRET_ACCESS_KEY": "synthetic-secret-key",
}


class MediaSettingsTests(SimpleTestCase):
    def load_settings(self, **values):
        with patch.dict(
            os.environ, {"DJANGO_SECRET_KEY": "synthetic", **values}, clear=True
        ):
            return runpy.run_path(Path(__file__).parents[1] / "settings.py")

    def test_filesystem_default_and_staticfiles_are_independent_of_r2(self):
        default = self.load_settings()["STORAGES"]
        hosted_settings = self.load_settings(**R2_ENV)
        hosted = hosted_settings["STORAGES"]
        self.assertEqual(
            default["default"],
            {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        )
        self.assertEqual(hosted["staticfiles"], default["staticfiles"])
        self.assertEqual(
            hosted["default"],
            {
                "BACKEND": "core.r2_storage.PrivateR2Storage",
                "OPTIONS": {
                    "account_id": "a" * 32,
                    "bucket_name": "openpandect",
                    "access_key": "synthetic-access-key",
                    "secret_key": "synthetic-secret-key",
                },
            },
        )
        self.assertEqual(hosted["default"]["OPTIONS"], hosted_settings["PANDECT_R2"])

    def test_shared_r2_settings_are_available_with_filesystem_media(self):
        local = self.load_settings(**(R2_ENV | {"PANDECT_MEDIA_BACKEND": "filesystem"}))
        self.assertEqual(
            local["STORAGES"]["default"],
            {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        )
        self.assertEqual(local["PANDECT_R2"]["bucket_name"], "openpandect")

    def test_unsupported_backend_fails_at_startup(self):
        with self.assertRaisesMessage(ImproperlyConfigured, "PANDECT_MEDIA_BACKEND"):
            self.load_settings(PANDECT_MEDIA_BACKEND="typo")

    def test_partial_or_unsafe_r2_configuration_fails_at_startup(self):
        for name, value in (
            ("PANDECT_R2_ACCOUNT_ID", "example.invalid/"),
            ("PANDECT_R2_BUCKET", "../bucket"),
            ("PANDECT_R2_ACCESS_KEY_ID", ""),
            ("PANDECT_R2_SECRET_ACCESS_KEY", " "),
        ):
            with (
                self.subTest(name=name),
                self.assertRaisesMessage(ImproperlyConfigured, "R2 media requires"),
            ):
                self.load_settings(**(R2_ENV | {name: value}))
