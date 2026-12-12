"""Common authorization and navigation contracts for people and vehicles."""

from django.contrib.admin.models import DELETION, LogEntry
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from cases.models import Case, CaseMembership


class RecordAdminContract:
    def test_creation_case_choices_include_only_owned_or_editor_cases(self):
        for user in (self.owner, self.editor):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(self.url("add"))
                self.assertEqual(response.status_code, 200)
                self.assertCountEqual(
                    response.context["adminform"].form.fields["case"].queryset,
                    [self.case],
                )
                response = self.client.post(
                    self.url("add"), self.data(case=self.other_case.pk)
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn("case", response.context["adminform"].form.errors)
        self.assertEqual(type(self.record).objects.count(), 2)

    def test_no_editable_cases_denies_creation_including_unrelated_superuser(self):
        for user in (self.viewer, self.superuser):
            with self.subTest(user=user):
                self.client.force_login(user)
                self.assertEqual(self.client.get(self.url("add")).status_code, 403)
                self.assertEqual(
                    self.client.post(self.url("add"), self.data()).status_code, 403
                )

    def test_shared_superuser_obeys_viewer_and_editor_roles(self):
        membership = CaseMembership.objects.create(case=self.case, user=self.superuser)
        self.client.force_login(self.superuser)
        self.assertEqual(
            self.client.get(self.url("change", self.record)).status_code, 200
        )
        self.assertEqual(
            self.client.post(self.url("change", self.record), self.data()).status_code,
            403,
        )
        membership.role = CaseMembership.Role.EDITOR
        membership.save()
        self.assertRedirects(
            self.client.post(
                self.url("change", self.record), self.data(notes="Edited")
            ),
            self.url(),
        )
        self.assertEqual(
            self.client.post(
                self.url("delete", self.record), {"post": "yes"}
            ).status_code,
            403,
        )

    def test_only_owner_can_delete_and_deletion_is_logged(self):
        self.client.force_login(self.editor)
        for method in (self.client.get, self.client.post):
            self.assertEqual(
                method(self.url("delete", self.record), {"post": "yes"}).status_code,
                403,
            )
        self.client.force_login(self.owner)
        self.assertEqual(
            self.client.get(self.url("delete", self.record)).status_code, 200
        )
        response = self.client.post(self.url("delete", self.record), {"post": "yes"})
        self.assertRedirects(response, self.url())
        self.assertFalse(type(self.record).objects.filter(pk=self.record.pk).exists())
        self.assertTrue(
            LogEntry.objects.filter(
                object_id=str(self.record.pk), action_flag=DELETION
            ).exists()
        )
        self.assertTrue(
            type(self.record).objects.filter(pk=self.other_record.pk).exists()
        )

    def test_case_and_timestamps_cannot_be_forged_after_creation(self):
        other_owned_case = Case.objects.create(owner=self.owner)
        original_created_at = self.record.created_at
        for user, target in (
            (self.owner, other_owned_case),
            (self.editor, self.other_case),
        ):
            with self.subTest(user=user):
                self.client.force_login(user)
                response = self.client.get(self.url("change", self.record))
                self.assertNotContains(response, 'name="case"')
                self.assertNotContains(response, 'name="created_at"')
                self.assertNotContains(response, 'name="updated_at"')
                response = self.client.post(
                    self.url("change", self.record),
                    self.data(
                        case=target.pk, created_at="2000-01-01", updated_at="2000-01-01"
                    ),
                )
                self.assertRedirects(response, self.url())
                self.record.refresh_from_db()
                self.assertEqual(self.record.case, self.case)
                self.assertEqual(self.record.created_at, original_created_at)
                self.assertGreater(self.record.updated_at.year, 2000)

    def test_outsider_and_unrelated_superuser_cannot_access_direct_urls(self):
        for user in (self.outsider, self.superuser):
            self.client.force_login(user)
            for action in ("change", "history", "delete"):
                with self.subTest(user=user, action=action):
                    self.assertRedirects(
                        self.client.get(self.url(action, self.record)),
                        reverse("admin:index"),
                    )
                    self.assertRedirects(
                        self.client.post(
                            self.url(action, self.record), self.data(post="yes")
                        ),
                        reverse("admin:index"),
                    )
        self.assertTrue(type(self.record).objects.filter(pk=self.record.pk).exists())

    def test_model_permissions_are_required_for_each_write_operation(self):
        opts = self.record._meta
        for action, record in (
            ("add", None),
            ("change", self.record),
            ("delete", self.record),
        ):
            denied = f"{action}_{opts.model_name}"
            with self.subTest(denied=denied):
                self.owner.user_permissions.set(
                    Permission.objects.filter(
                        content_type__app_label=opts.app_label
                    ).exclude(codename=denied)
                )
                self.client.force_login(self.owner)
                response = self.client.post(
                    self.url(action, record), self.data(post="yes")
                )
                self.assertEqual(response.status_code, 403)
        self.assertEqual(type(self.record).objects.count(), 2)

    def test_revoked_membership_takes_effect_in_an_existing_session(self):
        original_updated_at = self.record.updated_at
        self.client.force_login(self.editor)
        self.assertEqual(
            self.client.get(self.url("change", self.record)).status_code, 200
        )
        self.assertEqual(self.client.get(self.url("add")).status_code, 200)
        self.editor_membership.delete()
        response = self.client.get(self.url())
        self.assertEqual(list(response.context["cl"].queryset), [self.other_record])
        self.assertEqual(
            self.client.post(self.url("add"), self.data()).status_code, 403
        )
        for action in ("change", "history", "delete"):
            with self.subTest(action=action):
                self.assertRedirects(
                    self.client.get(self.url(action, self.record)),
                    reverse("admin:index"),
                )
                self.assertRedirects(
                    self.client.post(
                        self.url(action, self.record), self.data(post="yes")
                    ),
                    reverse("admin:index"),
                )
        self.record.refresh_from_db()
        self.assertEqual(self.record.updated_at, original_updated_at)

    def test_editor_downgrade_between_get_and_post_prevents_writes(self):
        self.client.force_login(self.editor)
        self.assertEqual(self.client.get(self.url("add")).status_code, 200)
        self.assertEqual(
            self.client.get(self.url("change", self.record)).status_code, 200
        )
        self.editor_membership.role = CaseMembership.Role.VIEWER
        self.editor_membership.save()
        self.assertEqual(
            self.client.post(self.url("add"), self.data()).status_code, 403
        )
        self.assertEqual(
            self.client.post(self.url("change", self.record), self.data()).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(self.url("change", self.record)).status_code, 200
        )

    def test_bulk_deletion_is_disabled(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            self.url(),
            {
                "action": "delete_selected",
                "_selected_action": self.record.pk,
                "post": "yes",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(type(self.record).objects.filter(pk=self.record.pk).exists())

    def test_csrf_is_required_for_writes(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.owner)
        for action, record in (
            ("add", None),
            ("change", self.record),
            ("delete", self.record),
        ):
            with self.subTest(action=action):
                self.assertEqual(
                    client.post(
                        self.url(action, record), self.data(post="yes")
                    ).status_code,
                    403,
                )


class RecordNavigationContract:
    def check_record_navigation(self, record, query, create_data, edit_data):
        self.client.force_login(self.owner)
        html_query = query.replace("&", "&amp;")
        collection = self.client.get(self.url() + query)
        self.assertContains(collection, self.url("create") + html_query)
        create = self.client.get(self.url("create") + query)
        self.assertContains(create, self.url() + html_query)
        response = self.client.post(self.url("create") + query, create_data)
        created = type(record).objects.get(case=self.case, **create_data)
        self.assertRedirects(
            response, self.url("detail", created) + query, fetch_redirect_response=False
        )

        response = self.client.post(
            self.url("edit", record) + query,
            self.edit_data(**edit_data),
        )
        self.assertRedirects(
            response,
            self.url("detail", record) + query,
            fetch_redirect_response=False,
        )
        detail = self.client.get(self.url("detail", created) + query)
        self.assertContains(detail, self.url("delete", created) + html_query)
        confirmation = self.client.get(self.url("delete", created) + query)
        self.assertContains(confirmation, self.url("detail", created) + html_query)
        response = self.client.post(
            self.url("delete", created) + query,
            {
                "confirm": "on",
                "revision": confirmation.context["form"]["revision"].value(),
            },
        )
        self.assertRedirects(
            response, self.url() + query, fetch_redirect_response=False
        )
