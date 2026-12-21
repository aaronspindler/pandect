from urllib.parse import urlsplit
from uuid import uuid4

from django.test import RequestFactory, SimpleTestCase
from django.urls import get_script_prefix, reverse, set_script_prefix

from core.evidence.citation_navigation import (
    citation_link,
    citation_navigation_context,
    record_navigation,
)


class CitationNavigationTests(SimpleTestCase):
    def test_profile_propagates_no_nested_or_unrelated_returns(self):
        case_id, record_id, run_id = (uuid4() for _ in range(3))
        profile = reverse("people:detail", args=[case_id, record_id])
        search = reverse("core:search:results", args=[case_id])
        local = search + "?q=Riley&local_only=1"
        link = citation_link(profile, local, case_id, "Back to case search")
        factory = RequestFactory()
        _, params = record_navigation(factory.get(link), case_id)
        self.assertIn("source_return", params)
        for destination, origin in (
            (profile, search + "?q=Riley"),
            (link, local),
            (profile, local + "&source_return=forged"),
            (profile, reverse("core:analysis:detail", args=[case_id, run_id])),
        ):
            nested = citation_link(destination, origin, case_id, "Back to case search")
            _, params = record_navigation(factory.get(nested), case_id)
            self.assertNotIn("source_return", params)
        foreign = reverse("core:analysis:sighting_detail", args=[uuid4(), run_id])
        self.assertEqual(citation_link(foreign, profile, case_id, "Back"), foreign)

    def test_record_return_is_signed_for_one_same_case_reader(self):
        case_id, foreign_case, record_id, source_id = (uuid4() for _ in range(4))
        source = reverse("core:evidence:detail", args=[case_id, "text", source_id])
        for route in ("people:detail", "vehicle:detail", "geo:trip_detail"):
            with self.subTest(route=route):
                origin = reverse(route, args=[case_id, record_id])
                foreign = reverse(route, args=[foreign_case, record_id])
                for unsafe in (
                    foreign,
                    "//example.test" + origin,
                    "https://example.test",
                ):
                    self.assertEqual(
                        citation_link(source, unsafe, case_id, "Back"), source
                    )
                link = citation_link(source, origin, case_id, "Back")
                factory = RequestFactory()
                self.assertEqual(
                    citation_navigation_context(factory.get(link))["citation_back_url"],
                    origin,
                )
                for altered in (
                    link + "x",
                    link.replace(str(source_id), str(uuid4())),
                    link.replace(str(case_id), str(foreign_case)),
                ):
                    self.assertEqual(
                        citation_navigation_context(factory.get(altered)), {}
                    )

    def test_signed_return_uses_the_application_mount(self):
        self.addCleanup(set_script_prefix, get_script_prefix())
        set_script_prefix("/pandect/")
        case_id, first_id, second_id, message_id = (uuid4() for _ in range(4))
        origin = reverse(
            "core:search:results", args=[case_id], query={"q": "synthetic"}
        )
        destination = reverse(
            "phone:conversation_detail",
            args=[case_id, first_id, second_id],
            query={"message": message_id},
        )
        cited = citation_link(destination, origin, case_id, "Back to case search")
        url = urlsplit(cited)
        request = RequestFactory().get(
            url.path.removeprefix("/pandect"),
            SCRIPT_NAME="/pandect",
            QUERY_STRING=url.query,
        )
        self.assertEqual(
            citation_navigation_context(request)["citation_back_url"], origin
        )
        self.assertEqual(
            citation_link(
                destination,
                origin.removeprefix("/pandect"),
                case_id,
                "Back to case search",
            ),
            destination,
        )
