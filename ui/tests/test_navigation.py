from django.test import RequestFactory, SimpleTestCase

from ui.navigation import list_params


class RecordNavigationTests(SimpleTestCase):
    def test_only_requested_page_fields_and_bounded_search_survive(self):
        request = RequestFactory().get(
            "/",
            {
                "q": " " + "x" * 240,
                "page": "999999999",
                "evidence_page": "2",
                "locations_page": "3",
                "next": "//example.test",
            },
        )
        self.assertEqual(
            list_params(request, "evidence_page"),
            {"q": "x" * 200, "page": "999999999", "evidence_page": "2"},
        )
        for value in ("9999999999", "²", "-3", "1.0", ""):
            with self.subTest(value=value):
                request = RequestFactory().get("/", {"page": value, "poi_page": value})
                self.assertEqual(list_params(request, "poi_page"), {})
