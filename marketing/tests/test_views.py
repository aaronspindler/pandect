from html.parser import HTMLParser
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

import pypdfium2
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.handlers.wsgi import WSGIHandler
from django.templatetags.static import static
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import get_script_prefix, resolve, reverse, set_script_prefix

from cases.models import Case, CaseMembership
from marketing.catalogue import IMPORTS
from text.models import TextEvidence

NAVIGATION_PAGES = {
    "home": "/",
    "evidence": "/evidence/",
    "trust": "/trust/",
    "roadmap": "/roadmap/",
    "investigations": "/investigations/",
    "self_hosting": "/self-hosting/",
}
PRACTICAL_PAGES = {
    "first_case": "/getting-started/",
    "share_records": "/sharing-records/",
}
INVESTIGATION_GUIDES = {
    "guide_personal_timelines": "/investigations/personal-timelines/",
    "guide_workplace_incidents": "/investigations/workplace-incidents/",
    "guide_vehicle_and_fleet": "/investigations/vehicle-and-fleet/",
    "guide_property_claims": "/investigations/property-claims/",
    "guide_consumer_disputes": "/investigations/consumer-disputes/",
    "guide_public_records": "/investigations/public-records/",
    "guide_infidelity": "/investigations/infidelity/",
    "guide_child_support": "/investigations/child-support/",
    "guide_spousal_support": "/investigations/spousal-support/",
}
EXAMPLE_PAGES = {
    "investigation_incidents": "/investigations/incidents/",
    "investigation_osint": "/investigations/osint/",
    "investigation_communications": "/investigations/communications/",
    "investigation_vehicle_location": "/investigations/vehicle-location/",
    **INVESTIGATION_GUIDES,
}
PUBLIC_PAGES = {**NAVIGATION_PAGES, **EXAMPLE_PAGES, **PRACTICAL_PAGES}
PUBLIC_ORIGIN = "https://public.example.test"
PACKET_PATH = "/examples/bay-4-packet.html"


class SearchMarkup(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.title = ""
        self.in_title = False
        self.elements = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, dict(attrs)))
        if tag == "title":
            self.in_title = True

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data

    def attributes(self, tag, attribute, value):
        return [
            attrs
            for element, attrs in self.elements
            if element == tag and attrs.get(attribute) == value
        ]


@override_settings(
    PANDECT_PUBLIC_ORIGIN=PUBLIC_ORIGIN,
    ALLOWED_HOSTS=["alternate.example.test"],
    SECURE_SSL_REDIRECT=False,
)
class MarketingSearchTests(SimpleTestCase):
    def setUp(self):
        self.client.defaults["HTTP_HOST"] = "alternate.example.test"

    def test_crawler_resources_are_public_and_read_only(self):
        for path, content_type in (
            ("/robots.txt", "text/plain"),
            ("/sitemap.xml", "application/xml"),
        ):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["Content-Type"].split(";")[0], content_type)
                response = self.client.head(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, b"")
                self.assertEqual(self.client.post(path).status_code, 405)

    def test_sitemap_contains_only_canonical_public_pages(self):
        response = self.client.get(reverse("marketing:sitemap"))
        namespace = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        sitemap = ElementTree.fromstring(response.content)
        self.assertEqual(sitemap.tag, f"{namespace}urlset")
        self.assertCountEqual(
            [url.text for url in sitemap.findall(f"{namespace}url/{namespace}loc")],
            [PUBLIC_ORIGIN + path for path in PUBLIC_PAGES.values()],
        )

    def test_sitemap_trailing_slash_redirects_to_the_xml_resource(self):
        path = "/sitemap.xml/"
        canonical = reverse("marketing:sitemap")
        for method in (self.client.get, self.client.head):
            with self.subTest(method=method.__name__):
                self.assertRedirects(method(path), canonical, status_code=301)
        self.assertEqual(self.client.post(path).status_code, 405)

    def test_unknown_investigation_returns_not_found(self):
        self.assertEqual(self.client.get("/investigations/unknown/").status_code, 404)

    def test_examples_directory_lists_each_case_and_links_back_from_details(self):
        directory = reverse("marketing:investigations")
        response = self.client.get(directory)
        self.assertContains(response, 'id="investigations-heading"')
        main = response.content.decode().split("<main", 1)[1].split("</main>", 1)[0]
        markup = SearchMarkup(main)
        for path in EXAMPLE_PAGES.values():
            with self.subTest(path=path):
                self.assertEqual(len(markup.attributes("a", "href", path)), 1)
                detail = self.client.get(path)
                back_links = SearchMarkup(detail.content.decode()).attributes(
                    "a", "class", "textlink story-back"
                )
                self.assertEqual([link["href"] for link in back_links], [directory])

    def test_search_availability_and_retention_are_visible(self):
        features = self.client.get(reverse("marketing:evidence"))
        self.assertContains(features, "Pandect counts exact matches locally.")
        self.assertContains(features, "unless you choose Local only")
        self.assertNotContains(features, "search across eligible cases")
        trust = self.client.get(reverse("marketing:trust"))
        self.assertContains(trust, "all eligible text and filtering metadata")
        self.assertContains(trust, "The private search index stays with Cloudflare.")
        self.assertContains(trust, "request deletion separately")

    def test_self_hosting_links_to_setup_and_operations(self):
        response = self.client.get(reverse("marketing:self_hosting"))
        for url in (
            "https://github.com/aaronspindler/pandect/blob/main/README.md#get-started",
            "https://github.com/aaronspindler/pandect/blob/main/docs/operations.md",
        ):
            with self.subTest(url=url):
                self.assertContains(response, f'href="{url}"')

    def test_robots_allows_search_bots_to_fetch_public_pages_and_login(self):
        response = self.client.get(reverse("marketing:robots"))
        robots = RobotFileParser()
        robots.parse(response.content.decode().splitlines())
        self.assertEqual(robots.site_maps(), [f"{PUBLIC_ORIGIN}/sitemap.xml"])
        paths = (*PUBLIC_PAGES.values(), reverse("account_login"))
        for bot in ("Googlebot", "bingbot", "OAI-SearchBot"):
            for path in paths:
                with self.subTest(bot=bot, path=path):
                    self.assertTrue(robots.can_fetch(bot, PUBLIC_ORIGIN + path))

    def test_sharing_metadata_matches_page_metadata_and_canonical_urls(self):
        titles, descriptions = set(), set()
        for name, path in PUBLIC_PAGES.items():
            with self.subTest(page=name):
                self.assertEqual(reverse(f"marketing:{name}"), path)
                canonical = PUBLIC_ORIGIN + path
                response = self.client.get(path, {"utm_source": "synthetic"})
                self.assertEqual(response.status_code, 200)
                self.assertNotIn("X-Robots-Tag", response)
                markup = SearchMarkup(response.content.decode())
                self.assertEqual(
                    [
                        tag["href"]
                        for tag in markup.attributes("link", "rel", "canonical")
                    ],
                    [canonical],
                )
                self.assertTrue(markup.title.strip())
                (description,) = markup.attributes("meta", "name", "description")
                self.assertTrue(description["content"].strip())
                titles.add(markup.title)
                descriptions.add(description["content"])
                for property_name, content in {
                    "og:title": markup.title,
                    "og:description": description["content"],
                    "og:url": canonical,
                    "og:type": "website",
                    "og:site_name": "Pandect",
                    "og:image": PUBLIC_ORIGIN + static("ui/brand/apple-touch-icon.png"),
                }.items():
                    self.assertEqual(
                        markup.attributes("meta", "property", property_name),
                        [
                            {"property": property_name, "content": content},
                        ],
                    )
        self.assertEqual(len(titles), len(PUBLIC_PAGES))
        self.assertEqual(len(descriptions), len(PUBLIC_PAGES))

    def test_only_home_declares_the_website_name(self):
        for name in PUBLIC_PAGES:
            with self.subTest(page=name):
                path = reverse(f"marketing:{name}")
                response = self.client.get(path)
                if name == "home":
                    self.assertContains(
                        response, 'itemtype="https://schema.org/WebSite"'
                    )
                    self.assertContains(
                        response, '<meta itemprop="name" content="Pandect">', html=True
                    )
                    markup = SearchMarkup(response.content.decode())
                    urls = [
                        attrs.get("href", attrs.get("content"))
                        for _, attrs in markup.elements
                        if attrs.get("itemprop") == "url"
                    ]
                    self.assertEqual(urls, [f"{PUBLIC_ORIGIN}/"])
                else:
                    self.assertNotContains(
                        response, 'itemtype="https://schema.org/WebSite"'
                    )

    def test_catalogue_filters_remain_functional_at_one_canonical_url(self):
        path = reverse("marketing:evidence")
        response = self.client.get(
            path, {"type": "documents", "utm_source": "synthetic"}
        )
        self.assertEqual(response.context["selected_family"]["id"], "documents")
        for tag in (
            f'<link rel="canonical" href="{PUBLIC_ORIGIN}{path}">',
            f'<meta property="og:url" content="{PUBLIC_ORIGIN}{path}">',
        ):
            self.assertContains(response, tag, html=True)

    def test_home_examples_are_public_views_of_one_canonical_page(self):
        path = reverse("marketing:home")
        for value, selected in (
            ("", "conversations"),
            ("conversations", "conversations"),
            ("vehicle-locations", "vehicle-locations"),
            ("documents", "documents"),
            ("unknown-example", "conversations"),
        ):
            with self.subTest(value=value):
                response = self.client.get(path, {"example": value})
                self.assertEqual(response.status_code, 200)
                markup = SearchMarkup(response.content.decode())
                self.assertTrue(markup.attributes("section", "id", selected))
                self.assertEqual(
                    markup.attributes("link", "rel", "canonical")[0]["href"],
                    PUBLIC_ORIGIN + path,
                )

    def test_internal_content_links_preserve_the_wsgi_mount(self):
        self.addCleanup(set_script_prefix, get_script_prefix())
        application = WSGIHandler()
        factory = RequestFactory(HTTP_HOST="alternate.example.test")
        prefix = "/pandect"
        expected_content_links = {
            "/": "/investigations/communications/",
            "/?example=documents": "/evidence/?type=documents#analysis-native_text",
            "/evidence/?type=communications": "/investigations/communications/",
            "/getting-started/": "/examples/safety-hold-notice.pdf#page=2",
            "/sharing-records/": PACKET_PATH,
        }
        for path in dict.fromkeys((*PUBLIC_PAGES.values(), *expected_content_links)):
            with self.subTest(path=path):
                request = factory.get(path, SCRIPT_NAME=prefix)
                response = application(request.environ, lambda status, headers: None)
                self.addCleanup(response.close)
                self.assertEqual(response.status_code, 200)
                markup = SearchMarkup(response.content.decode())
                hrefs = {
                    attrs["href"]
                    for tag, attrs in markup.elements
                    if tag == "a" and "href" in attrs
                }
                self.assertIn("https://github.com/aaronspindler/pandect", hrefs)
                for href in hrefs:
                    if href.startswith("/") and not href.startswith("/static/"):
                        self.assertTrue(href.startswith(prefix + "/"), href)
                if path in expected_content_links:
                    self.assertIn(prefix + expected_content_links[path], hrefs)

    def test_safety_notice_links_to_its_cited_page_and_downloads_the_original(self):
        path = reverse("marketing:safety_notice")
        page = self.client.get(reverse("marketing:home"), {"example": "documents"})
        links = SearchMarkup(page.content.decode())
        self.assertTrue(links.attributes("a", "href", path + "#page=2"))
        self.assertTrue(links.attributes("a", "href", path + "?download=1"))

        bodies = []
        for url in (path, path + "?download=1", "/examples/invitation.pdf?download=1"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "application/pdf")
            bodies.append(
                b"".join(response.streaming_content)
                if response.streaming
                else response.content
            )
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="Safety hold notice.pdf"',
        )
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(bodies[0], bodies[2])
        quote = "Bay 4 remains closed until Safety signs the release."
        self.assertContains(page, quote)
        with pypdfium2.PdfDocument(bodies[0]) as pdf:
            self.assertEqual(len(pdf), 3)
            self.assertIn(quote, pdf[1].get_textpage().get_text_range())
        self.assertEqual(self.client.head(path).status_code, 200)
        self.assertEqual(self.client.post(path).status_code, 405)

    def test_sharing_guide_opens_a_standalone_three_exhibit_packet(self):
        guide = self.client.get(PRACTICAL_PAGES["share_records"])
        (link,) = SearchMarkup(guide.content.decode()).attributes(
            "a", "href", PACKET_PATH
        )
        self.assertNotIn("download", link)
        response = self.client.get(PACKET_PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"].split(";")[0], "text/html")
        self.assertNotIn("attachment", response.get("Content-Disposition", ""))
        self.assertEqual(
            response["Content-Security-Policy"],
            "default-src 'none'; style-src 'unsafe-inline'; sandbox",
        )
        html = response.content.decode()
        self.assertIn("fictional", html.casefold())
        self.assertIn("Only after Safety signs the release.", html)
        self.assertIn("Bay 4 remains closed until Safety signs the release.", html)
        self.assertEqual(
            self.client.get("/examples/dinner-packet.html").content, response.content
        )
        markup = SearchMarkup(html)
        exhibits = {f"exhibit-{number}" for number in range(1, 4)}
        self.assertEqual(
            {attrs.get("id") for tag, attrs in markup.elements if tag == "article"},
            exhibits,
        )
        self.assertEqual(
            {attrs["href"] for _, attrs in markup.elements if "href" in attrs},
            {"#" + exhibit for exhibit in exhibits},
        )
        (policy,) = markup.attributes("meta", "http-equiv", "Content-Security-Policy")
        self.assertIn("default-src 'none'", policy["content"])
        self.assertEqual(self.client.head(PACKET_PATH).status_code, 200)
        self.assertEqual(self.client.post(PACKET_PATH).status_code, 405)


class MarketingPageTests(TestCase):
    pages = PUBLIC_PAGES

    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user(
            username="marketing-owner", email="marketing-owner@example.com"
        )
        EmailAddress.objects.create(
            user=cls.owner, email=cls.owner.email, verified=True, primary=True
        )
        cls.case = Case.objects.create(
            owner=cls.owner, name="Private case sentinel 97341"
        )
        cls.evidence = TextEvidence.objects.create(
            case=cls.case,
            uploaded_by=cls.owner,
            title="Private evidence sentinel 24973",
            body="Private source sentinel 54832",
        )

    def test_public_import_catalogue_covers_every_intake_link(self):
        self.client.force_login(self.owner)
        response = self.client.get(
            reverse("core:evidence:create", args=(self.case.pk,))
        )
        self.assertContains(response, 'aria-labelledby="import-records-heading"')
        menu = (
            response.content.decode()
            .split('aria-labelledby="import-records-heading"', 1)[1]
            .split("</nav>", 1)[0]
        )
        routes = [
            resolve(urlsplit(attrs["href"]).path).view_name
            for tag, attrs in SearchMarkup(menu).elements
            if tag == "a"
        ]
        catalogue = {
            "phone:imessage_upload": "imessage_import",
            "phone:imessage_html_upload": "imessage_import",
            "phone:instagram_start": "instagram_messages",
            "core:evidence:create": "telegram_channel",
            "phone:screenshot_upload": "screenshot_messages",
            "phone:call_history_upload": "call_history",
            "geo:vehicle_import_upload": "vehicle_locations",
        }
        self.assertCountEqual(routes, catalogue)
        self.assertEqual(set(catalogue.values()), set(IMPORTS))

    def test_public_pages_and_navigation_work_without_an_account(self):
        self_hosting = reverse("marketing:self_hosting")
        for name in self.pages:
            with self.subTest(page=name):
                response = self.client.get(reverse(f"marketing:{name}"))
                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, "marketing/base.html")
                self.assertContains(response, 'href="#main-content"')
                self.assertContains(response, reverse("account_login"))
                html = response.content.decode()
                header = html.split("<header", 1)[1].split("</header>", 1)[0]
                footer = html.split("<footer", 1)[1].split("</footer>", 1)[0]
                for nav in ("home", "evidence", "investigations"):
                    self.assertIn(f'href="{NAVIGATION_PAGES[nav]}"', header)
                self.assertNotIn('href="/trust/"', header)
                self.assertIn('href="/getting-started/"', header)
                self.assertIn("Data and access", footer)
                for nav in ("trust", "roadmap", "self_hosting"):
                    self.assertIn(f'href="{NAVIGATION_PAGES[nav]}"', footer)
                directory = f'href="{NAVIGATION_PAGES["investigations"]}"'
                self.assertEqual(footer.count(directory), 1)
                for path in PRACTICAL_PAGES.values():
                    self.assertIn(f'href="{path}"', footer)
                    if path != PRACTICAL_PAGES["first_case"]:
                        self.assertNotIn(f'href="{path}"', header)
                for path in EXAMPLE_PAGES.values():
                    self.assertNotIn(f'href="{path}"', footer)
                    self.assertNotIn(f'href="{path}"', header)
                self.assertEqual(html.count(f'href="{self_hosting}"'), 1)
                self.assertIn(
                    'id="self-hosting" href="https://github.com/aaronspindler/pandect"',
                    footer,
                )
                self.assertContains(response, 'id="self-hosting-heading"')
                self.assertNotIn(reverse("marketing:roadmap"), header)
                self.assertNotIn(reverse("marketing:product"), html)
                self.assertNotIn('href="/hosting/"', html)
                self.assertEqual(
                    self.client.head(reverse(f"marketing:{name}")).status_code, 200
                )
                self.assertEqual(
                    self.client.post(reverse(f"marketing:{name}")).status_code, 405
                )

    def test_marketing_loads_its_styles_without_the_product_stylesheet(self):
        response = self.client.get(reverse("marketing:home"))
        self.assertContains(response, static("ui/primitives.css"))
        self.assertContains(response, static("marketing/marketing.css"))
        self.assertNotContains(response, static("ui/app.css"))
        self.assertNotContains(response, static("core/evidence.js"))

    def test_previous_product_url_redirects_to_the_public_overview(self):
        for user in (None, self.owner):
            if user:
                self.client.force_login(user)
            response = self.client.get(reverse("marketing:product"))
            self.assertRedirects(response, reverse("marketing:home"), status_code=301)
            self.assertEqual(
                self.client.head(reverse("marketing:product")).status_code, 301
            )
            self.assertEqual(
                self.client.post(reverse("marketing:product")).status_code, 405
            )

    @override_settings(
        PANDECT_LOCAL_AI={},
        PANDECT_AI_GATEWAY={},
        PANDECT_GEOCODER_URL="",
        PANDECT_MAP_CONTEXT_URL="",
    )
    def test_public_pages_render_without_case_queries_or_configured_services(self):
        for path in (
            *self.pages.values(),
            PACKET_PATH,
            "/?example=documents",
            "/?example=vehicle-locations",
            "/evidence/?type=communications",
        ):
            with self.subTest(path=path):
                request = RequestFactory().get(path)
                request.user = AnonymousUser()
                request.resolver_match = resolve(request.path)
                with self.assertNumQueries(0):
                    response = request.resolver_match.func(request)
                self.assertEqual(response.status_code, 200)

    def test_public_pages_never_include_private_case_material(self):
        users = [None, self.owner]
        for role in ("viewer", "editor", "unrelated", "revoked"):
            user = get_user_model().objects.create_user(username=f"marketing-{role}")
            if role != "unrelated":
                membership = CaseMembership.objects.create(
                    case=self.case,
                    user=user,
                    role="viewer" if role == "revoked" else role,
                )
                if role == "revoked":
                    membership.delete()
            users.append(user)
        for user in users:
            self.client.logout()
            if user:
                self.client.force_login(user)
            for path in (*self.pages.values(), PACKET_PATH):
                with self.subTest(user=str(user), path=path):
                    response = self.client.get(path)
                    for private_value in (
                        self.case.name,
                        str(self.case.pk),
                        self.evidence.title,
                        self.evidence.body,
                        str(self.evidence.pk),
                    ):
                        self.assertNotContains(response, private_value)

    def test_signed_in_visitors_keep_the_workspace_shortcut(self):
        self.client.force_login(self.owner)
        for name in self.pages:
            response = self.client.get(reverse(f"marketing:{name}"))
            self.assertEqual(response.status_code, 200)
            header = (
                response.content.decode()
                .split("<header", 1)[1]
                .split("</header>", 1)[0]
            )
            self.assertIn("Open workspace", header)
            self.assertIn(reverse("cases:case_list"), header)
            self.assertNotIn(reverse("account_login"), header)

    def test_marketing_does_not_bypass_case_authentication_or_verification(self):
        case_url = reverse("cases:case_detail", args=(self.case.pk,))
        self.assertRedirects(
            self.client.get(case_url), reverse("account_login") + f"?next={case_url}"
        )
        EmailAddress.objects.filter(user=self.owner).update(verified=False)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse("marketing:home")).status_code, 200)
        self.assertRedirects(self.client.get(case_url), reverse("account_email"))
        response = self.client.get(case_url, HTTP_ACCEPT="application/json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "verification_required")
