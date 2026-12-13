from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse

from cases.models import CaseMembership
from core.case_search.cloudflare import HostedSearchError
from core.case_search.notices import NOTICES
from core.case_search.tests.fixtures import CONFIG, indexed
from core.tests.testing import EvidenceViewTestMixin
from phone.models import TextMessageEvidence


class CollectionFragmentTests(EvidenceViewTestMixin, TestCase):
    def test_collection_fragments_share_authorized_filters_and_pagination(self):
        source = self.text()
        self.enterContext(indexed(self.case, [("original", "text", source.pk)]))
        routes = (
            (reverse("cases:case_list"), {}, "cases"),
            (reverse("people:list", args=[self.case.pk]), {}, "people"),
            (reverse("vehicle:list", args=[self.case.pk]), {}, "vehicles"),
            (reverse("core:analysis:browse", args=[self.case.pk]), {}, "findings"),
            (self.url("list"), {"view": "gallery", "type": "image"}, "images"),
            (self.url("list"), {"type": "text"}, "evidence"),
            (self.url("detail", source), {"type": "text"}, "evidence"),
        )
        self.login("viewer")
        for url, params, kind in routes:
            with self.subTest(kind=kind, url=url):
                params = params | {"q": "Original", "page": 1}
                page = self.client.get(url, params)
                fragment = self.client.get(
                    url, params, HTTP_X_PANDECT_LIVE="collection"
                )
                self.assertContains(fragment, f'data-collection-kind="{kind}"')
                self.assertNotContains(fragment, "<!doctype html>")
                self.assertNotContains(fragment, 'id="evidence-reader"')
                self.assertIn("X-Pandect-Live", fragment["Vary"])
                self.assertEqual(fragment["X-Pandect-Live"], "collection")
                # Evidence places its summary above the full-page filter toolbar.
                overview, records_start, records = fragment.content.partition(
                    b'<div data-collection-kind="evidence"'
                )
                if records_start and overview.strip():
                    self.assertIn(overview.strip(), page.content)
                    self.assertIn((records_start + records).strip(), page.content)
                else:
                    self.assertIn(fragment.content.strip(), page.content)
        CaseMembership.objects.filter(
            case=self.case, user=self.users["viewer"]
        ).delete()
        for url, params, kind in routes[1:]:
            with self.subTest(revoked=kind):
                response = self.client.get(
                    url, params, HTTP_X_PANDECT_LIVE="collection"
                )
                self.assertEqual(response.status_code, 404)
                self.assertNotIn("X-Pandect-Live", response)
        response = self.client.get(routes[0][0], HTTP_X_PANDECT_LIVE="collection")
        self.assertNotContains(response, self.case.name)

    def test_people_and_vehicles_fall_back_to_case_fields_without_hiding_rows(self):
        from vehicle.models import Vehicle

        self.person.first_name = "Local"
        self.person.last_name = "Example"
        self.person.phone_number = "555-0198"
        self.person.save()
        self.person.social_accounts.create(platform="Synthetic", username="harbour")
        vehicle = Vehicle.objects.create(
            case=self.case,
            make="Demo",
            model="Hatch",
            year=2025,
            license_plate="ABC-123",
        )
        Vehicle.objects.create(case=self.other_case, license_plate="ABC-123")
        self.login("viewer")
        for code in (
            "search_disabled",
            "search_configuration",
            "search_preparing",
            "search_unavailable",
        ):
            self.case.external_ai_enabled = code != "search_disabled"
            self.case.save(update_fields=["external_ai_enabled"])
            configured = code in {"search_preparing", "search_unavailable"}
            with (
                self.settings(PANDECT_CLOUDFLARE_SEARCH=CONFIG if configured else {}),
                patch(
                    "core.case_search.hosted.hits", side_effect=HostedSearchError(code)
                ) as hits,
            ):
                for route, queries, expected in (
                    (
                        "people:list",
                        ("Local Example", "555-0198", "harbour"),
                        self.person,
                    ),
                    ("vehicle:list", ("Demo Hatch", "2025", "abc-123"), vehicle),
                ):
                    for query in queries:
                        with self.subTest(route=route, code=code, query=query):
                            response = self.client.get(
                                reverse(route, args=[self.case.pk]), {"q": query}
                            )
                            self.assertEqual(
                                list(response.context["page_obj"]), [expected]
                            )
                            if configured:
                                self.assertContains(
                                    response, "Showing local field matches."
                                )
                            else:
                                self.assertNotContains(response, "ranked passages")
                if code == "search_disabled":
                    hits.assert_not_called()

    def test_unavailable_search_is_explained_in_each_replaceable_collection(self):
        self.case.external_ai_enabled = False
        self.case.save(update_fields=["external_ai_enabled"])
        source = self.text()
        self.login("viewer")
        targets = [
            (reverse("core:analysis:browse", args=[self.case.pk]), {}),
            (self.url("list"), {"type": "image", "view": "gallery"}),
            (self.url("list"), {}),
            (self.url("detail", source), {}),
        ]
        for code in ("search_disabled", "search_unavailable"):
            if code == "search_unavailable":
                self.enterContext(indexed(self.case, []))
                self.enterContext(
                    patch(
                        "core.case_search.cloudflare.request",
                        side_effect=HostedSearchError(code),
                    )
                )
            for url, params in targets:
                for headers in ({}, {"X-Pandect-Live": "collection"}):
                    with self.subTest(url=url, code=code, headers=headers):
                        response = self.client.get(
                            url, params | {"q": "dispatch"}, headers=headers
                        )
                        self.assertContains(response, NOTICES[code], count=1)
                        self.assertNotContains(response, "No matching ")
                        cleared = self.client.get(url, params, headers=headers)
                        self.assertNotContains(cleared, NOTICES[code])

    def test_selected_evidence_filter_skips_the_original_and_findings(self):
        source = self.text()
        self.enterContext(indexed(self.case, [("original", "text", source.pk)]))
        self.login("owner")
        with patch(
            "core.evidence.workspace_views.evidence_findings_context"
        ) as findings:
            response = self.client.get(
                self.url("detail", source),
                {"q": "café", "type": "text", "state": "all"},
                HTTP_X_PANDECT_LIVE="collection",
            )
        self.assertContains(response, source.title)
        self.assertContains(response, 'aria-current="true"')
        findings.assert_not_called()

    def test_progress_poll_skips_the_collection_and_reader(self):
        source = TextMessageEvidence.objects.create(
            case=self.case,
            uploaded_by=self.users["owner"],
            sender=self.person,
            recipient=self.person,
            title="Saved message",
            body="A synthetic retained message.",
        )
        self.login("viewer")
        with (
            patch("core.evidence.workspace_views._list_context") as collection,
            patch("phone.presentation.reader_context") as reader,
        ):
            response = self.client.get(
                self.url("detail", source, kind="text-message"),
                {"q": "café"},
                HTTP_X_PANDECT_LIVE="1",
            )
        self.assertContains(response, 'id="evidence-findings"')
        collection.assert_not_called()
        reader.assert_not_called()
