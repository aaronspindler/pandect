from unittest.mock import patch

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from cases.models import Case, CaseMembership
from core.evidence.retention import set_evidence_archive
from people.models import Person
from socialmedia.models import SherlockCandidate, SherlockScan, SherlockSiteResult
from text.models import TextEvidence


class SherlockViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        for role in ("owner", "viewer", "unrelated"):
            user = get_user_model().objects.create_user(
                username=f"sherlock-view-{role}", email=f"{role}@example.test"
            )
            EmailAddress.objects.create(
                user=user, email=user.email, primary=True, verified=True
            )
            setattr(cls, role, user)
        cls.case = Case.objects.create(owner=cls.owner, name="Public profiles")
        cls.other_case = Case.objects.create(owner=cls.unrelated, name="Other case")
        CaseMembership.objects.create(case=cls.case, user=cls.viewer)
        cls.person = Person.objects.create(case=cls.case, first_name="Avery")
        cls.other_person = Person.objects.create(case=cls.case, first_name="Morgan")
        cls.scan = SherlockScan.objects.create(
            person=cls.person,
            username="riverfox",
            requested_by=cls.owner,
            status="complete",
            sherlock_version="0.16.2",
            catalogue="a" * 64,
        )
        cls.candidate = SherlockCandidate.objects.create(
            person=cls.person,
            site="Example Site",
            username="riverfox",
            profile_url="https://example.test/riverfox",
        )
        SherlockSiteResult.objects.create(
            scan=cls.scan,
            site=cls.candidate.site,
            status="found",
            candidate=cls.candidate,
            is_new=True,
        )
        cls.source = TextEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.owner,
            title="Synthetic interview",
            body="Sample",
        )
        cls.foreign_source = TextEvidence.objects.create(
            case=cls.other_case,
            uploaded_by=cls.unrelated,
            title="Other interview",
            body="Other synthetic sample",
        )

    def url(self, name, *args, person=None):
        return reverse(
            f"socialmedia:sherlock_{name}",
            args=[self.case.pk, (person or self.person).pk, *args],
        )

    def test_run_form_preserves_person_navigation_and_selects_one_username(self):
        self.client.force_login(self.owner)
        self.person.social_accounts.create(
            platform="Example Site", username="@riverfox"
        )
        url = self.url("scans") + "?q=avery&page=2"
        response = self.client.get(url)
        self.assertContains(response, "?q=avery&amp;page=2#social-accounts")
        self.assertContains(response, "@riverfox")
        with patch(
            "socialmedia.sherlock_views.queue_scan", return_value=self.scan
        ) as queue:
            self.assertEqual(
                self.client.post(
                    url, {"saved_username": "@riverfox", "new_username": "another"}
                ).status_code,
                400,
            )
            queue.assert_not_called()
            response = self.client.post(url, {"saved_username": "@riverfox"})
            queue.assert_called_once_with(self.owner, self.person, "riverfox")
        self.assertRedirects(
            response,
            self.url("scan", self.scan.pk) + "?q=avery&page=2",
            fetch_redirect_response=False,
        )

    def test_scan_and_candidate_review_keep_the_originating_history_page(self):
        self.client.force_login(self.owner)
        SherlockScan.objects.bulk_create(
            [
                SherlockScan(
                    person=self.person,
                    requested_by=self.owner,
                    username=f"later-{i}",
                    status="complete",
                )
                for i in range(25)
            ]
        )
        history = self.url("scans") + "?scan_page=2"
        scan = self.url("scan", self.scan.pk) + "?scan_page=2"
        self.assertContains(self.client.get(history), f'href="{scan}"')
        self.assertEqual(self.client.get(scan).context["scans_url"], history)

        review_query = "?scan_page=2&results=all&result_page=1"
        for view in ("attach", "history"):
            response = self.client.get(
                self.url(view, self.scan.pk, self.candidate.pk) + review_query
            )
            self.assertEqual(response.context["scans_url"], history)
            self.assertEqual(
                response.context["scan_url"],
                self.url("scan", self.scan.pk) + review_query + "#profiles",
            )
            if view == "attach":
                self.assertContains(
                    response, '<input type="hidden" name="scan_page" value="2">'
                )

    def test_viewer_sees_results_and_has_no_review_or_launch_controls(self):
        self.client.force_login(self.viewer)
        list_url = self.url("scans")
        scan_url = self.url("scan", self.scan.pk)
        action = self.url("decide", self.scan.pk, self.candidate.pk)
        self.assertNotContains(self.client.get(list_url), "Run scan")
        response = self.client.get(scan_url)
        self.assertContains(
            response,
            '<a class="record-link sherlock-profile-url" '
            'href="https://example.test/riverfox" target="_blank" '
            'rel="noopener noreferrer">https://example.test/riverfox'
            '<span class="visually-hidden"> (opens in a new tab)</span></a>',
            html=True,
        )
        self.assertNotContains(response, "Attach to person")
        SherlockCandidate.objects.filter(pk=self.candidate.pk).update(
            profile_url="https://example.test/riverfox\t"
        )
        self.assertContains(self.client.get(scan_url), "Profile URL unavailable")
        self.assertEqual(self.client.post(list_url).status_code, 403)
        self.assertEqual(self.client.post(action).status_code, 403)
        self.assertEqual(
            self.client.get(
                self.url("scan", self.scan.pk, person=self.other_person)
            ).status_code,
            404,
        )
        self.client.force_login(self.unrelated)
        self.assertEqual(self.client.get(scan_url).status_code, 404)

    def test_evidence_picker_and_attached_review_keep_a_scoped_citation(self):
        self.client.force_login(self.owner)
        url = self.url("attach", self.scan.pk, self.candidate.pk)
        response = self.client.get(
            url, {"evidence_q": "interview", "evidence_type": "text"}
        )
        self.assertContains(response, self.source.title)
        self.assertNotContains(response, self.foreign_source.title)
        rejected = self.client.post(
            url,
            {
                "expected_status": "pending",
                "evidence": f"text:{self.foreign_source.pk}",
            },
        )
        self.assertContains(
            rejected, "Choose an active evidence item from this case.", status_code=400
        )
        self.assertEqual(
            self.client.post(
                url,
                {"expected_status": "pending", "evidence": f"text:{self.source.pk}"},
            ).status_code,
            302,
        )
        scan_url = self.url("scan", self.scan.pk)
        evidence_url = reverse(
            "core:evidence:detail", args=[self.case.pk, "text", self.source.pk]
        )
        self.assertContains(self.client.get(scan_url), "No profiles need review")
        self.assertContains(self.client.get(scan_url + "?results=all"), evidence_url)
        detail_url = reverse("people:detail", args=[self.case.pk, self.person.pk])
        self.assertContains(self.client.get(detail_url), "Sherlock profile and review")

        review = self.candidate.reviews.get()
        set_evidence_archive(
            self.owner, self.case.pk, "text", self.source.pk, archived=True
        )
        history_url = self.url("history", self.scan.pk, self.candidate.pk)
        self.assertContains(self.client.get(history_url), evidence_url)
        self.candidate.reviews.filter(pk=review.pk).update(evidence_sha256="0" * 64)
        history = self.client.get(history_url)
        self.assertContains(history, self.source.title)
        self.assertContains(history, "source unavailable")
        self.assertNotContains(history, evidence_url)

    def test_decision_follows_next_pending_profile_and_keeps_scope(self):
        self.client.force_login(self.owner)
        next_candidate = SherlockCandidate.objects.create(
            person=self.person,
            site="Second",
            username="riverfox",
            profile_url="https://second.test/riverfox",
        )
        SherlockSiteResult.objects.create(
            scan=self.scan,
            candidate=next_candidate,
            status="found",
            site=next_candidate.site,
        )
        url = (
            self.url("decide", self.scan.pk, self.candidate.pk)
            + "?results=all&scan_page=2"
        )
        response = self.client.post(
            url, {"decision": "dismissed", "expected_status": "pending"}
        )
        self.assertIn("results=all", response.url)
        self.assertIn("scan_page=2", response.url)
        self.assertTrue(response.url.endswith(f"#profile-{next_candidate.pk}"))
        follow = self.client.post(
            self.url("decide", self.scan.pk, next_candidate.pk),
            {"decision": "attached", "expected_status": "pending"},
        )
        self.assertTrue(follow.url.endswith("#profiles"))

    def test_reopened_profile_retains_the_earlier_dismissal(self):
        self.client.force_login(self.owner)
        url = self.url("decide", self.scan.pk, self.candidate.pk)
        self.client.post(url, {"decision": "dismissed", "expected_status": "pending"})
        dismissal = self.candidate.reviews.get()
        self.client.post(
            url,
            {
                "decision": "pending",
                "expected_status": "dismissed",
                "expected_review_id": dismissal.pk,
            },
        )
        self.assertContains(
            self.client.get(self.url("scan", self.scan.pk)), "Undecided"
        )
        history = self.client.get(self.url("history", self.scan.pk, self.candidate.pk))
        self.assertContains(history, "Dismissed")
        self.assertContains(history, "Reopened")

    def test_stale_evidence_attachment_returns_to_the_current_profile_decision(self):
        self.client.force_login(self.owner)
        attachment = self.url("attach", self.scan.pk, self.candidate.pk)
        self.assertContains(self.client.get(attachment), 'name="expected_review_id"')

        # All results can put this profile on another page than Needs review.
        for index in range(25):
            candidate = SherlockCandidate.objects.create(
                person=self.person,
                site=f"Earlier site {index}",
                username=self.scan.username,
                profile_url=f"https://example.test/profile/{index}",
                status="dismissed",
            )
            SherlockSiteResult.objects.create(
                scan=self.scan, site=candidate.site, status="found", candidate=candidate
            )
        decision = self.url("decide", self.scan.pk, self.candidate.pk)
        self.client.post(
            decision, {"decision": "dismissed", "expected_status": "pending"}
        )
        dismissal = self.candidate.reviews.get()
        self.client.post(
            decision,
            {
                "decision": "pending",
                "expected_status": "dismissed",
                "expected_review_id": dismissal.pk,
            },
        )

        response = self.client.post(
            attachment,
            {"expected_status": "pending", "evidence": f"text:{self.source.pk}"},
            follow=True,
        )
        expected = (
            self.url("scan", self.scan.pk)
            + f"?results=all&result_page=2#profile-{self.candidate.pk}"
        )
        self.assertEqual(response.redirect_chain, [(expected, 302)])
        self.assertContains(response, f'id="profile-{self.candidate.pk}"')
        self.assertContains(response, "Review the newer decision")
        self.assertContains(response, "Undecided")
        self.assertFalse(self.person.social_accounts.exists())

    def test_editing_an_account_identity_detaches_the_original_profile(self):
        self.client.force_login(self.owner)
        self.client.post(
            self.url("decide", self.scan.pk, self.candidate.pk),
            {"decision": "attached", "expected_status": "pending"},
        )
        self.candidate.refresh_from_db()
        account = self.candidate.social_account
        url = reverse(
            "socialmedia:social_account_edit",
            args=[self.case.pk, self.person.pk, account.pk],
        )
        form_values = {"platform": account.platform, "username": account.username}
        for values in ({"source": "New citation"}, {"username": "another-profile"}):
            form_values.update(values)
            revision = self.client.get(url).context["form"]["revision"].value()
            response = self.client.post(url, form_values | {"revision": revision})
            self.assertEqual(response.status_code, 302)
            self.candidate.refresh_from_db()
            self.assertEqual(
                self.candidate.social_account_id,
                None if "username" in values else account.pk,
            )
        self.assertEqual(self.candidate.reviews.get().decision, "attached")
        self.assertContains(
            self.client.get(self.url("scan", self.scan.pk) + "?results=all"),
            "Association removed",
        )
