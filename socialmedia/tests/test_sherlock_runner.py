from socket import socketpair
from types import SimpleNamespace
from unittest.mock import Mock, patch
from weakref import ref

from django.db import connections
from django.test import SimpleTestCase
from requests import Request, Response
from requests.adapters import HTTPAdapter
from requests.exceptions import InvalidURL, RequestException
from sherlock_project import sherlock
from sherlock_project.result import QueryStatus

from socialmedia import sherlock_runner


class SherlockRunnerTests(SimpleTestCase):
    def test_pinned_catalogue_includes_adult_sites_and_honors_exclusions(self):
        seen = {}

        def sherlock_results(username, sites, notify, timeout):
            seen.update(sites)
            return {
                site: {
                    "status": SimpleNamespace(status=QueryStatus.CLAIMED),
                    "http_status": 200,
                    "url_user": config["url"].replace("{}", username),
                    "response_text": b"discard this",
                }
                for site, config in sites.items()
            }

        with patch.object(sherlock, "sherlock", side_effect=sherlock_results):
            version, digest, outcomes = sherlock_runner._scan(
                "synthetic-handle", authorize=Mock()
            )

        self.assertEqual(version, "0.16.2")
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(len(outcomes), 481)
        self.assertTrue(any(config.get("isNSFW") for config in seen.values()))
        by_site = {item["site"]: item for item in outcomes}
        self.assertNotIn("Reddit", seen)
        self.assertEqual(
            by_site["Reddit"],
            {"profile_url": "", "site": "Reddit", "status": "skipped"},
        )
        self.assertEqual(
            by_site["GitHub"],
            {
                "profile_url": "https://www.github.com/synthetic-handle",
                "site": "GitHub",
                "status": "found",
            },
        )

    def test_coverage_distinguishes_site_outcomes(self):
        for status, http_status, expected in (
            (QueryStatus.ILLEGAL, "", "skipped"),
            (QueryStatus.WAF, 200, "blocked"),
            (QueryStatus.CLAIMED, 429, "blocked"),
            (QueryStatus.CLAIMED, 503, "failed"),
            (QueryStatus.UNKNOWN, "?", "failed"),
            (QueryStatus.AVAILABLE, 404, "not_found"),
            (QueryStatus.AVAILABLE, 405, "failed"),
            (QueryStatus.AVAILABLE, 408, "failed"),
        ):
            with self.subTest(status=status, http_status=http_status):
                result = {
                    "status": SimpleNamespace(status=status),
                    "http_status": http_status,
                    "url_user": "https://example.org/synthetic-handle",
                }
                self.assertEqual(
                    sherlock_runner._site_outcome(
                        "Example", result, {"errorType": "status_code"}
                    ),
                    {"site": "Example", "status": expected, "profile_url": ""},
                )

    def test_catalogued_absence_codes_and_redirects_remain_no_match(self):
        for code, configuration in (
            (400, {"errorType": "status_code", "errorCode": [400]}),
            (204, {"errorType": "status_code", "errorCode": 204}),
            (302, {"errorType": "response_url"}),
        ):
            with self.subTest(code=code):
                item = sherlock_runner._site_outcome(
                    "Example",
                    {
                        "status": SimpleNamespace(status=QueryStatus.AVAILABLE),
                        "http_status": code,
                        "url_user": "https://example.org/synthetic-handle",
                    },
                    configuration,
                )
                self.assertEqual(item["status"], "not_found")

    def test_completed_batch_does_not_keep_sherlock_futures_alive(self):
        futures = []

        def probe(username, sites, notify, timeout):
            self.assertTrue(all(future() is None for future in futures))
            for config in sites.values():
                config["request_future"] = Mock()
                futures.append(ref(config["request_future"]))
            return {}

        with patch.object(sherlock, "sherlock", new=probe):
            sherlock_runner._scan("synthetic-handle", authorize=Mock())

        self.assertGreater(len(futures), sherlock_runner.SITE_BATCH_SIZE)
        self.assertTrue(all(future() is None for future in futures))

    def test_connection_skips_private_addresses_and_pins_the_checked_ip(self):
        private = (2, 1, 6, "", ("127.0.0.1", 443))
        public = (2, 1, 6, "", ("8.8.8.8", 443))
        with (
            patch.object(
                sherlock_runner.socket, "getaddrinfo", return_value=[private, public]
            ) as resolve,
            patch.object(sherlock_runner.socket, "socket") as make_socket,
        ):
            result = sherlock_runner._public_connection(("example.org", 443), 4)

        resolve.assert_called_once_with("example.org.", 443, family=2, type=1)
        make_socket.assert_called_once()
        make_socket.return_value.connect.assert_called_once_with(("8.8.8.8", 443))
        self.assertIs(result, make_socket.return_value)

    def test_connection_does_not_attempt_private_destinations(self):
        with (
            patch.object(
                sherlock_runner.socket,
                "getaddrinfo",
                return_value=[(2, 1, 6, "", ("169.254.169.254", 80))],
            ),
            patch.object(sherlock_runner.socket, "socket") as make_socket,
            self.assertRaises(OSError),
        ):
            sherlock_runner._public_connection(("redirect.example.org", 80), 4)
        make_socket.assert_not_called()

    def test_adapter_rejects_uncatalogued_hosts_and_caps_bodies(self):
        adapter = sherlock_runner._BoundedAdapter({"example.org"}, Mock())
        with patch.object(HTTPAdapter, "send") as send:
            unknown = Request("GET", "https://uncatalogued.example.com").prepare()
            with self.assertRaises(InvalidURL):
                adapter.send(unknown)
            send.assert_not_called()

            response = Response()
            response.iter_content = Mock(return_value=iter([b"12", b"34"]))
            response.raw = Mock()
            send.return_value = response
            request = Request("GET", "https://www.example.org").prepare()
            with (
                patch.object(sherlock_runner, "RESPONSE_LIMIT", 3),
                self.assertRaises(RequestException),
            ):
                adapter.send(request)

        self.assertEqual(request.headers["Accept-Encoding"], "identity")
        response.raw.close.assert_called_once()

    def test_adapter_rejects_compressed_bodies_before_consuming_them(self):
        adapter = sherlock_runner._BoundedAdapter({"example.org"}, Mock())
        response = Response()
        response.headers["Content-Encoding"] = "gzip"
        response.iter_content = Mock()
        response.raw = Mock()
        request = Request("GET", "https://example.org").prepare()
        with (
            patch.object(HTTPAdapter, "send", return_value=response),
            self.assertRaisesMessage(RequestException, "unsupported content encoding"),
        ):
            adapter.send(request)

        response.iter_content.assert_not_called()
        response.raw.close.assert_called_once()

    def test_sherlock_futures_use_the_guarded_adapter(self):
        catalogue = b"""{
          "Example": {
            "errorType": "status_code",
            "url": "https://example.org/{}",
            "urlMain": "https://example.org/"
          }
        }"""
        response = Response()
        response.status_code = 200
        response.headers["Content-Encoding"] = "gzip"
        response.iter_content = Mock()
        response.raw = Mock(spec=["close", "release_conn"])
        response.url = "https://example.org/synthetic-handle"
        with (
            patch.object(sherlock_runner, "files") as package,
            patch.object(
                HTTPAdapter, "send", autospec=True, return_value=response
            ) as transport,
        ):
            package.return_value.joinpath.return_value.read_bytes.return_value = (
                catalogue
            )
            _, _, outcomes = sherlock_runner._scan("synthetic-handle", authorize=Mock())

        transport.assert_called_once()
        adapter, request = transport.call_args.args
        self.assertIsInstance(adapter, sherlock_runner._BoundedAdapter)
        self.assertEqual(request.method, "HEAD")
        self.assertEqual(request.headers["Accept-Encoding"], "identity")
        self.assertTrue(transport.call_args.kwargs["stream"])
        response.iter_content.assert_not_called()
        response.raw.close.assert_called_once()
        self.assertEqual(
            outcomes,
            [
                {
                    "site": "Example",
                    "status": "found",
                    "profile_url": response.url,
                }
            ],
        )

    def test_runner_checks_access_before_launch(self):
        with (
            patch.object(sherlock_runner.subprocess, "Popen") as launch,
            self.assertRaisesMessage(sherlock_runner.SherlockScanError, "Case access"),
        ):
            sherlock_runner.run_sherlock(
                "synthetic-handle", still_authorized=lambda: False
            )
        launch.assert_not_called()

    def test_parent_rechecks_each_probe_and_revocation_blocks_the_transport(self):
        still_authorized = Mock(side_effect=[True, False])
        parent, child = socketpair()
        response = Response()
        response.raw = Mock()
        request = Request("HEAD", "https://example.org").prepare()
        with (
            parent,
            child,
            patch.object(connections, "close_all") as close_connections,
            patch.object(HTTPAdapter, "send", return_value=response) as transport,
            sherlock_runner._serve_probe_authorization(parent, still_authorized),
        ):
            authorize = sherlock_runner._probe_authorizer(child)
            adapter = sherlock_runner._BoundedAdapter({"example.org"}, authorize)
            adapter.send(request)
            for _ in range(2):
                with self.assertRaises(sherlock_runner.SherlockScanError):
                    adapter.send(request)

        self.assertEqual(still_authorized.call_count, 2)
        transport.assert_called_once()
        close_connections.assert_called_once()

    def test_expiring_scan_preserves_coverage_for_sites_not_reached(self):
        with (
            patch.object(sherlock_runner, "monotonic", side_effect=[0, 300]),
            patch.object(sherlock, "sherlock") as probe,
        ):
            _, _, outcomes = sherlock_runner._scan("synthetic-handle", authorize=Mock())

        probe.assert_not_called()
        self.assertEqual(len(outcomes), 481)
        self.assertEqual(sum(item["status"] == "failed" for item in outcomes), 434)
