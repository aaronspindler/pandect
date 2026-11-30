from urllib.parse import urlsplit
from uuid import uuid4

from django.test import RequestFactory, SimpleTestCase
from django.urls import get_script_prefix, reverse, set_script_prefix

from core.evidence.citation_navigation import citation_link, citation_navigation_context


class CitationNavigationTests(SimpleTestCase):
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
