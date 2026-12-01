from django.http import HttpRequest
from django.test import SimpleTestCase, override_settings
from django.views.debug import SafeExceptionReporterFilter


class CaseTransferSecretTests(SimpleTestCase):
    @override_settings(PANDECT_CASE_TRANSFER_IDENTITY_KEY="synthetic-wrapping-value")
    def test_exception_reports_redact_the_wrapping_key(self):
        name = "PANDECT_CASE_TRANSFER_IDENTITY_KEY"
        request = HttpRequest()
        request.META[name] = "synthetic-wrapping-value"
        reporter = SafeExceptionReporterFilter()

        self.assertEqual(
            reporter.get_safe_settings()[name], reporter.cleansed_substitute
        )
        self.assertEqual(
            reporter.get_safe_request_meta(request)[name], reporter.cleansed_substitute
        )
