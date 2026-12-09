import codecs
import hashlib
import json
import os
import tempfile
import threading
import time
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from django.test import SimpleTestCase

from request_activity import bodies
from request_activity.redaction import CredentialPolicy, UnsafeBody


class AuditPolicyTests(SimpleTestCase):
    def setUp(self):
        self.policy = CredentialPolicy.from_environment(b"test-key" * 8, 1)

    def test_order_repeat_use_and_new_header_rules(self):
        pairs = [
            (b"x-build", b"old-value"),
            (b"X-Build", b"old-value"),
            (b"cookie", b"ui=light; sessionid=synthetic; csrftoken=proof"),
            (b"authorization", b"Bearer synthetic"),
        ]
        before = self.policy.headers(pairs)
        with patch.dict(
            os.environ, {"PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS": "X-Build"}
        ):
            after = CredentialPolicy.from_environment(self.policy.key, 1).headers(pairs)
        self.assertEqual(
            before[:2], [["x-build", "old-value"], ["X-Build", "old-value"]]
        )
        self.assertEqual(self.policy.headers(pairs), before)
        self.assertEqual(after[0][1], after[1][1])
        self.assertNotIn("old-value", str(after))
        self.assertIn("ui=light", before[2][1])
        self.assertIn(self.policy.fingerprint("synthetic"), before[2][1])
        self.assertIn(self.policy.fingerprint("synthetic"), before[3][1])
        self.assertNotIn("proof", str(after))

    def test_password_headers_are_redacted_and_unfamiliar_headers_are_preserved(self):
        names = "X-Password, Sec-CH-UA-Platform"
        with patch.dict(
            os.environ, {"PANDECT_REQUEST_ACTIVITY_CREDENTIAL_HEADERS": names}
        ):
            policy = CredentialPolicy.from_environment(self.policy.key, 1)
        for name in ("Password", "x-PaSsWoRd"):
            self.assertEqual(policy.header_kind(name), "password")
            self.assertEqual(policy.header(name, "synthetic-secret"), "[redacted]")
        for name in ("X-Client-Secret", "SEC-CH-UA-PLATFORM"):
            self.assertEqual(policy.header_kind(name), "credential")
            self.assertEqual(policy.header(name, "value"), policy.fingerprint("value"))
        self.assertIsNone(policy.header_kind("X-Password-Policy"))
        self.assertEqual(policy.header("X-Password-Policy", "original"), "original")

    def test_target_referrer_and_nested_continuation(self):
        case_path = "/cases/example/search/?q=original%20search&q=twice"
        self.assertEqual(self.policy.target(case_path), case_path)
        for target in [
            "/invitations/synthetic-secret/",
            "/accounts/password/reset/key/123-synthetic-secret/",
            "/accounts%252Fconfirm-email%252Fsynthetic-secret/",
            "https://usr:synthetic-secret@example.test/path",
            "/?next=%2Finvitations%2Fsynthetic-secret%2F",
            "/?next=%2Fcases%2F%3Ftoken%3Dsynthetic-secret",
            "/?%74oken=synthetic-secret",
        ]:
            with self.subTest(target=target):
                self.assertNotIn("synthetic-secret", self.policy.target(target))
                self.assertNotIn(
                    "synthetic-secret", self.policy.header("Referer", target)
                )

    def test_fingerprints_distinguish_literal_percent_and_decoded_space(self):
        first = self.policy.target("/?token=a%2520b")
        second = self.policy.target("/?token=a%20b")
        self.assertIn(self.policy.fingerprint("a%20b"), first)
        self.assertIn(self.policy.fingerprint("a b"), second)
        self.assertNotEqual(first, second)
        malformed = 'sessionid="synthetic;fragment=another"'
        self.assertEqual(
            self.policy.header("Cookie", malformed), self.policy.fingerprint(malformed)
        )

    def test_structured_fields_are_redacted_with_ordinary_bytes_preserved(self):
        self.assertEqual(self.policy.form(b"x=a+b&x=a%20b"), b"x=a+b&x=a%20b")
        self.assertEqual(
            self.policy.json(b'  {"note": [1.00, "x"]}\n'), b'  {"note": [1.00, "x"]}\n'
        )
        clean = self.policy.json(
            b'{"data":{"recov\\u0065ry_code":"proof", "password1":"secret"}}'
        )
        self.assertNotIn(b"proof", clean)
        self.assertNotIn(b"secret", clean)
        self.assertEqual(json.loads(clean)["data"]["password1"], "[redacted]")
        with self.assertRaises(UnsafeBody):
            self.policy.json(b'{"a":1,"a":2}')

    def test_json_url_strings_at_root_and_in_nested_arrays(self):
        url = "https://host.test/invitations/synthetic-invite/?token=synthetic-token"
        protected = self.policy.target(url)
        self.assertNotIn("synthetic", protected)
        for original, expected in (
            (url, protected),
            ([url, [url]], [protected, [protected]]),
            ({"links": [[{"urls": [url]}]]}, {"links": [[{"urls": [protected]}]]}),
            ({"token": url}, {"token": self.policy.fingerprint(url)}),
            ({"password": [url]}, {"password": "[redacted]"}),
        ):
            with self.subTest(original=original):
                retained = self.policy.json(json.dumps(original).encode())
                self.assertEqual(json.loads(retained), expected)
        for raw in (b'  "/ordinary/"\n', b' [ [ "/path/?q=a+b" , 1.000 ] ] '):
            self.assertEqual(self.policy.json(raw), raw)
        with self.assertRaises(UnsafeBody):
            self.policy.json(b'[{"link":"one", "link":"two"}]')

    def test_mixed_case_url_schemes_in_query_form_and_json(self):
        for scheme in ("HtTp://", "HTTPS://"):
            url = scheme + "example.test/?token=synthetic-secret"
            protected = self.policy.target(url)
            self.assertNotIn("synthetic-secret", protected)
            query = "next=" + quote(url, safe="")
            expected = "next=" + quote(protected, safe="")
            self.assertEqual(self.policy.target("/?" + query), "/?" + expected)
            self.assertEqual(self.policy.form(query.encode()), expected.encode())
            self.assertEqual(
                json.loads(self.policy.json(json.dumps([url]).encode())), [protected]
            )
        ordinary = b' [ "HtTpS://example.test/?q=ordinary" ] '
        self.assertEqual(self.policy.json(ordinary), ordinary)

    def test_changed_json_preserves_every_unrelated_lexeme_and_encoding(self):
        document = (
            '{\r\n "n" : 1.23456789012345678901234567890, "big":1e+99999,'
            '"small":-0.00000000E-500000, "str": "café \\u0061",'
            '"nested" : [42.00, { "pass\\u0077ord"  :  "change-me" } ] }\n'
        )
        expected = document.replace('"change-me"', '"[redacted]"')
        for encoding, bom in (
            ("utf-8", b""),
            ("utf-8", codecs.BOM_UTF8),
            ("utf-16-le", codecs.BOM_UTF16_LE),
            ("utf-16-be", codecs.BOM_UTF16_BE),
            ("utf-32-le", b""),
            ("utf-32-be", codecs.BOM_UTF32_BE),
        ):
            with self.subTest(encoding=encoding, bom=bom):
                self.assertEqual(
                    self.policy.json(bom + document.encode(encoding)),
                    bom + expected.encode(encoding),
                )
        with self.assertRaises(UnsafeBody):
            self.policy.json(b'{"password": {"a":1, "a": 2}}')

    def test_whitespace_urls_and_named_relative_continuations(self):
        for name, url in (
            ("source_url", " \tHtTpS://example.test/?token=marker \n"),
            ("note", " hT\rtPs://example.test/?token=marker "),
            ("next", "\u2002invitations/marker/\t"),
            ("next", " accounts/password/reset/key/marker/ "),
            ("return_to", "\t?token=marker "),
            ("return_to", r"invitations\marker"),
        ):
            with self.subTest(name=name, url=url):
                clean = self.policy.url_value(url, name)
                self.assertNotIn("marker", clean)
                self.assertEqual(
                    clean[: len(url) - len(url.lstrip())],
                    url[: len(url) - len(url.lstrip())],
                )
                self.assertTrue(clean.endswith(url[len(url.rstrip()) :]))
                query = name + "=" + quote(url, safe="")
                expected = name + "=" + quote(clean, safe="")
                self.assertEqual(self.policy.target("/?" + query), "/?" + expected)
                self.assertEqual(self.policy.form(query.encode()), expected.encode())
                self.assertEqual(
                    json.loads(self.policy.json(json.dumps({name: url}).encode())),
                    {name: clean},
                )
        for field in ("q", "note"):
            text = {field: "  invitations/ordinary-case-search/  "}
            original = json.dumps(text).encode()
            self.assertEqual(self.policy.json(original), original)

    def test_query_and_form_preserve_literal_percent_search_and_siblings(self):
        raw = r"q=%25FF&q=%25AB&token=private-value&note=drive\directory"
        expected = raw.replace(
            "private-value", self.policy.fingerprint("private-value")
        )
        self.assertEqual(
            self.policy.target("/cases/search/?" + raw), "/cases/search/?" + expected
        )
        self.assertEqual(self.policy.form(raw.encode()), expected.encode())
        malformed_key = b"q=%25FF&%FFprivate=unknown-value&keep=stuff%20here"
        self.assertEqual(
            self.policy.form(malformed_key),
            malformed_key.replace(b"unknown-value", b"[redacted]"),
        )

    def test_relative_continuations_use_the_actual_request_directory(self):
        for origin, destination in (
            ("/accounts/login/", "../confirm-email/synthetic-token/"),
            (
                "/accounts/login/",
                "../../accounts/a/../password/reset/key/synthetic-token/",
            ),
            ("/accounts/password/reset/", "./key/synthetic-token/"),
            ("/accounts/confirm-email/", "synthetic-token/"),
            ("/accounts/confirm-email/previous", "./synthetic-token/"),
            ("/cases/test/", "/accounts/./confirm-email/synthetic-token/"),
        ):
            with self.subTest(origin=origin, destination=destination):
                policy = CredentialPolicy.from_environment(
                    self.policy.key, self.policy.version, request_path=origin
                )
                safe = destination.replace(
                    "synthetic-token", policy.fingerprint("synthetic-token")
                )
                field = "next=" + quote(destination, safe="")
                expected = "next=" + quote(safe, safe="")
                self.assertEqual(
                    policy.target(origin + "?" + field),
                    origin.replace("previous", policy.fingerprint("previous"))
                    + "?"
                    + expected,
                )
                self.assertEqual(policy.form(field.encode()), expected.encode())
                self.assertEqual(
                    json.loads(policy.json(json.dumps({"next": destination}).encode())),
                    {"next": safe},
                )
        current = CredentialPolicy.from_environment(
            self.policy.key, 1, request_path="/accounts/confirm-email/previous/"
        )
        self.assertEqual(
            current.url_value("ordinary/child/", "next"), "ordinary/child/"
        )

    def test_nested_url_wrapper_preserves_real_credential_identity(self):
        for url in (
            "https://example.test/check?token=a%2520b",
            "/check?token=a%2520b",
            "/invitations/a%2520b/",
        ):
            clean = url.replace("a%2520b", self.policy.fingerprint("a%20b"))
            self.assertEqual(self.policy.target(url), clean)
            for depth in range(1, 4):
                url, clean = quote(url, safe=""), quote(clean, safe="")
                with self.subTest(url=url, depth=depth):
                    query = "wrapper=" + quote(url, safe="")
                    expected = "wrapper=" + quote(clean, safe="")
                    self.assertEqual(
                        self.policy.form(query.encode()), expected.encode()
                    )
                    self.assertEqual(self.policy.target("/?" + query), "/?" + expected)

    def test_token_paths_at_different_encoding_layers_preserve_raw_neighbors(self):
        path = (
            "/%61rchive/invitations/first%2520value/%2561ccounts/confirm-email/"
            "second%2520value/odd%2Fbut%2Fordinary/%ff"
        )
        suffix = "?q=%25FF&token=query-secret#sig=fragment-secret"
        expected = path.replace(
            "first%2520value", self.policy.fingerprint("first%20value")
        ).replace(
            "second%2520value", self.policy.fingerprint("second%20value")
        ) + suffix.replace(
            "query-secret", self.policy.fingerprint("query-secret")
        ).replace("fragment-secret", self.policy.fingerprint("fragment-secret"))
        self.assertEqual(self.policy.target(path + suffix), expected)
        compound = "misc%252Faccounts%252Fconfirm-email%252Fhidden-secret"
        self.assertEqual(
            self.policy.target(path + "/" + compound + suffix),
            expected.replace("?q=", "/[redacted]?q="),
        )

    def test_escaping_limit_withholds_path_and_preserves_safe_query_and_fragment(self):
        path = "/%25252525252Finvitations%25252525252Fprivate"
        tail = "?q=%25FF&token=private#sig=private"
        expected_tail = tail.replace("private", self.policy.fingerprint("private"))
        self.assertEqual(self.policy.target(path + tail), "[redacted]" + expected_tail)

    def test_named_relative_prefix_with_a_wrapped_query(self):
        nested = "ordinary/child?token=a%2520b&term=%25FF"
        clean = nested.replace("a%2520b", self.policy.fingerprint("a%20b"))
        for _ in range(3):
            nested, clean = quote(nested, safe=""), quote(clean, safe="")
            raw = "return_to=" + quote(nested, safe="") + "&q=%25FF"
            expected = "return_to=" + quote(clean, safe="") + "&q=%25FF"
            self.assertEqual(self.policy.form(raw.encode()), expected.encode())
            self.assertEqual(
                self.policy.target("/login/?" + raw), "/login/?" + expected
            )
        mixed = {"next": "invitations/ordinary-secret/%3Ftoken%3Dhidden-secret"}
        captured = self.policy.json(json.dumps(mixed).encode())
        self.assertNotIn(b"ordinary-secret", captured)
        self.assertNotIn(b"hidden-secret", captured)
        excessive = "ordinary?token=hidden-secret"
        for _ in range(5):
            excessive = quote(excessive, safe="")
        self.assertEqual(self.policy.url_value(excessive, "next"), "[redacted]")

    def test_wrapped_query_before_a_literal_fragment_or_query(self):
        protected = "directory/child?token=synthetic-secret"
        ordinary = "directory/child?q=%25FF"
        for _ in range(3):
            protected, ordinary = quote(protected, safe=""), quote(ordinary, safe="")
            for suffix in ("#details", "?page=2#details"):
                with self.subTest(protected=protected, suffix=suffix):
                    submission = {"next": protected + suffix, "q": "/tmp/%FF"}
                    retained = json.loads(
                        self.policy.json(json.dumps(submission).encode())
                    )
                    self.assertEqual(retained, {"next": "[redacted]", "q": "/tmp/%FF"})
                    self.assertEqual(
                        self.policy.url_value(ordinary + suffix, "next"),
                        ordinary + suffix,
                    )

    def test_path_shaped_literal_non_utf8_search_remains_verbatim(self):
        for value in ("/tmp/%FF", "/tmp/%25FF", "/tmp/%FF?q=literal", "%2ftmp%2f%25FF"):
            with self.subTest(value=value):
                query = "q=" + quote(value, safe="") + "&token=secret"
                expected = query.replace("secret", self.policy.fingerprint("secret"))
                self.assertEqual(
                    self.policy.target("/find/?" + query), "/find/?" + expected
                )
                self.assertEqual(self.policy.form(query.encode()), expected.encode())
                original = json.dumps({"note": value}).encode()
                self.assertEqual(self.policy.json(original), original)

    def test_signed_source_url_preserves_noncredential_fields(self):
        base = "https://objects.example.test/evidence?"
        ordinary = "X-Amz-Date=20200101&X-Amz-Expires=600&X-Amz-Algorithm=AWS4"
        pairs = (
            ("X-Amz-Credential", "synthetic-access"),
            ("X-Amz-Signature", "synthetic-signature"),
            ("X-Amz-Security-Token", "synthetic-session"),
        )
        url = base + ordinary + "".join(f"&{k}={v}" for k, v in pairs)
        safe = (
            base
            + ordinary
            + "".join(f"&{k}={self.policy.fingerprint(v)}" for k, v in pairs)
        )
        self.assertEqual(self.policy.header("Referer", url), safe)
        self.assertEqual(
            json.loads(self.policy.json(json.dumps({"source_url": url}).encode())),
            {"source_url": safe},
        )
        self.assertEqual(
            self.policy.header("X-Amz-Security-Token", "synthetic-session"),
            self.policy.fingerprint("synthetic-session"),
        )
        self.assertEqual(self.policy.header("X-Amz-Other", "original"), "original")

    def test_nested_password_names_take_precedence_in_query_and_form(self):
        query = "session[pass_word]=secret&token.info.password=secret&session[id]=proof"
        expected = (
            "session[pass_word]=[redacted]&token.info.password=[redacted]"
            "&session[id]=" + self.policy.fingerprint("proof")
        )
        self.assertEqual(self.policy.target("/?" + query), "/?" + expected)
        self.assertEqual(self.policy.form(query.encode()), expected.encode())


class BodyStorageTests(SimpleTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": str(self.directory)}
            )
        )
        self.policy = CredentialPolicy.from_environment(b"K" * 32, 3)
        self.uid = uuid4()
        self.addCleanup(self._release_capture_directory)

    def _release_capture_directory(self):
        self.assertTrue(bodies.drain_body_writers())
        with bodies._directories_lock:
            fd = bodies._capture_dirs.pop(self.directory, None)
            if fd is not None:
                os.close(fd)

    def make(self, ctype, *, encoding="", withhold_reason=""):
        return bodies.BodyCapture(
            self.uid,
            ctype,
            self.policy,
            content_encoding=encoding,
            withhold_reason=withhold_reason,
        )

    def finish(self, capture, *, complete=True, accept=True):
        ready = threading.Event()
        result = {}

        def done(metadata):
            result.update(metadata)
            ready.set()
            return accept

        capture.finish(complete, done)
        self.assertTrue(ready.wait(5))
        self.assertTrue(bodies.drain_body_writers())
        return result

    def read(self):
        with bodies.open_body(self.uid) as body:
            return body.read()

    def erase(self, event_id):
        with bodies.erasing_retained_body(event_id):
            pass

    def test_empty_unread_partial_and_delete(self):
        self.assertEqual(self.finish(self.make(""), complete=False)["state"], "unread")
        self.assertEqual(self.finish(self.make(""))["state"], "empty")
        capture = self.make("application/octet-stream")
        capture.feed(b"partial-data")
        result = self.finish(capture, complete=False)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["captured_bytes"], len(self.read()))
        self.erase(self.uid)
        with self.assertRaises(FileNotFoundError):
            self.read()

    def test_default_body_directory_survives_a_new_producer(self):
        install = self.directory
        self.directory = install / "data" / "request-bodies"
        with (
            self.settings(BASE_DIR=install),
            patch.dict(os.environ, {"PANDECT_REQUEST_ACTIVITY_BODY_DIR": ""}),
        ):
            capture = self.make("text/plain")
            capture.feed(b"durable body")
            self.assertEqual(self.finish(capture)["state"], "complete")
            self.assertEqual(self.directory.parent.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.directory.stat().st_mode & 0o777, 0o700)
            self._release_capture_directory()
            self.assertEqual(self.read(), b"durable body")

    def test_bodies_are_private_and_not_interpreted_as_paths(self):
        capture = self.make("application/octet-stream")
        capture.feed(b"123")
        self.assertEqual(self.finish(capture)["state"], "complete")
        result_path = self.directory / f"{self.uid}.body"
        self.assertEqual(result_path.stat().st_mode & 0o777, 0o600)
        with bodies.open_body(self.uid, expected_size=3) as body:
            self.assertEqual(body.read(), b"123")
        result_path.write_bytes(b"12")
        with self.assertRaises(OSError):
            bodies.open_body(self.uid, expected_size=3)
        with self.assertRaises(ValueError):
            bodies.open_body("../other")
        result_path.unlink()
        result_path.symlink_to(self.directory / "other")
        with self.assertRaises(OSError):
            bodies.open_body(self.uid)

    def test_replacing_body_volume_does_not_publish_or_acknowledge_deletion(self):
        first = self.make("application/octet-stream")
        first.feed(b"retained")
        self.assertEqual(self.finish(first)["state"], "complete")
        original_id, self.uid = self.uid, uuid4()
        link = os.link
        with tempfile.TemporaryDirectory(dir=self.directory.parent) as temporary:
            original = Path(temporary) / "old-volume"

            def replace_volume(*args, **kwargs):
                self.directory.rename(original)
                self.directory.mkdir(mode=0o700)
                return link(*args, **kwargs)

            with patch.object(bodies.os, "link", side_effect=replace_volume):
                writing = self.make("application/octet-stream")
                writing.feed(b"still being written")
                self.assertEqual(self.finish(writing)["state"], "unavailable")
            self.assertEqual(list(self.directory.iterdir()), [])
            self.assertEqual([p.stem for p in original.iterdir()], [str(original_id)])
            with self.assertRaises(OSError):
                self.erase(original_id)
            later = self.make("application/octet-stream")
            later.feed(b"new request")
            self.assertEqual(self.finish(later)["state"], "unavailable")
            self.directory.rmdir()
            original.rename(self.directory)
            self.erase(original_id)

    def test_split_secret_never_enters_durable_buffer(self):
        for ctype, pieces in (
            (
                "application/x-www-form-urlencoded",
                [b"%72eco", b"very_code=syn", b"thetic-secret&note=ok"],
            ),
            (
                "application/json",
                [b'{"reco', b'very_code":"sy', b'nthetic-secret","note":"ok"}'],
            ),
        ):
            with self.subTest(ctype=ctype):
                capture = self.make(ctype)
                for chunk in pieces:
                    capture.feed(chunk)
                self.assertEqual(self.finish(capture)["state"], "complete")
                self.assertNotIn(b"synthetic-secret", self.read())
                self.assertIn(b"note", self.read())
                self.erase(self.uid)
                capture = self.make(ctype)
                for chunk in pieces[:-1]:
                    capture.feed(chunk)
                self.assertEqual(
                    self.finish(capture, complete=False)["state"], "withheld"
                )
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_partial_staging_never_contains_unfinished_credential(self):
        marker = b"synthetic-private-recovery-value"
        ready = threading.Event()
        feed = bodies._BodyOutput.feed

        def observed(output, chunk):
            feed(output, chunk)
            ready.set()

        for ctype, prefix in (
            ("application/json", b'{"recovery_code":"'),
            ("application/x-www-form-urlencoded", b"recovery_code="),
            (
                "multipart/form-data; boundary=bound",
                b"--bound\r\n"
                b'Content-Disposition: form-data; name="recovery_code"\r\n\r\n',
            ),
        ):
            with (
                self.subTest(ctype=ctype),
                patch.object(bodies._BodyOutput, "feed", observed),
            ):
                ready.clear()
                capture = self.make(ctype)
                capture.feed(prefix + marker * 1024)
                try:
                    self.assertTrue(ready.wait(2))
                    staged = self.directory / f"{self.uid}.part"
                    self.assertNotIn(marker, staged.read_bytes())
                finally:
                    result = self.finish(capture, complete=False)
                self.assertEqual(result["state"], "withheld")
                self.assertEqual(list(self.directory.iterdir()), [])

    def test_ambiguous_or_oversize_structured_data_withholds_payload(self):
        with patch.object(bodies, "STRUCTURED_LIMIT", 12):
            capture = self.make("application/json")
            capture.feed(b'{"password":"synthetic"}')
            self.assertEqual(self.finish(capture)["state"], "withheld")
        for ctype in (
            "multipart/form-data; boundary=A; boundary=B",
            "application/json, text/plain",
            "application/octet-stream; charset=utf-8, application/json",
        ):
            capture = self.make(ctype)
            capture.feed(b"synthetic")
            self.assertEqual(self.finish(capture)["state"], "withheld")
        self.assertEqual(list(self.directory.iterdir()), [])

        capture = self.make('application/octet-stream; description="two, labels"')
        capture.feed(b"ordinary")
        self.assertEqual(self.finish(capture)["state"], "complete")
        self.assertEqual(self.read(), b"ordinary")

    def test_structured_body_and_field_size_limits(self):
        limit = 16 * 1024 * 1024
        for content_type, prefix, suffix, reason in (
            ("application/json", b'{"note":"', b'"}', "structured_body_too_large"),
            (
                "application/x-www-form-urlencoded",
                b"note=",
                b"",
                "structured_body_too_large",
            ),
            (
                "multipart/form-data; boundary=b",
                b'--b\r\nContent-Disposition: form-data; name="note"\r\n\r\n',
                b"\r\n--b--\r\n",
                "field_too_large",
            ),
        ):
            with self.subTest(content_type=content_type):
                value_size = limit
                if not content_type.startswith("multipart/form-data"):
                    value_size -= len(prefix) + len(suffix)
                value = b"a" * value_size
                retained = BytesIO()
                output = bodies._BodyOutput(self.make(content_type), retained.write)
                output.feed(prefix)
                output.feed(value)
                output.feed(suffix)
                output.finish(True)
                self.assertEqual(retained.getvalue(), prefix + value + suffix)

                output = bodies._BodyOutput(self.make(content_type), retained.write)
                output.feed(prefix)
                output.feed(value)
                with self.assertRaisesMessage(UnsafeBody, reason):
                    output.feed(b"a" + suffix)

    def test_ambiguous_form_encoding_withholds_original(self):
        for charset in ("", "; charset=utf-16"):
            capture = self.make("application/x-www-form-urlencoded" + charset)
            capture.feed("password=synthetic-secret".encode("utf-16-le"))
            self.assertEqual(self.finish(capture)["state"], "withheld")
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_unsupported_multipart_charset_writes_no_part_bytes(self):
        staged = []
        unlink = bodies._unlink

        def inspect_before_unlink(parent, name):
            if name.endswith(".part"):
                staged.append((self.directory / name).read_bytes())
            return unlink(parent, name)

        capture = self.make("multipart/form-data; boundary=b; charset=utf-16-le")
        raw = (
            b'--b\r\nContent-Disposition: form-data; name="'
            + "password".encode("utf-16-le")
            + b'"\r\n\r\nsynthetic-password\r\n--b--\r\n'
        )
        with patch.object(bodies, "_unlink", side_effect=inspect_before_unlink):
            capture.feed(raw)
            result = self.finish(capture)
        self.assertEqual(result["state"], "withheld")
        self.assertEqual(result["reason"], "unsupported_form_charset")
        self.assertEqual(result["observed_bytes"], len(raw))
        self.assertEqual(staged, [b""])
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_protected_body_framing_never_opens_storage(self):
        with patch.object(bodies, "_writer_directory") as open_writer:
            capture = self.make("text/plain", withhold_reason="protected_body_framing")
            capture.feed(b"")
            self.assertEqual(self.finish(capture, complete=False)["state"], "unread")
            capture = self.make("text/plain", withhold_reason="protected_body_framing")
            self.assertEqual(self.finish(capture)["state"], "empty")
            capture = self.make("text/plain", withhold_reason="protected_body_framing")
            capture.feed(b"secret")
            capture.feed(b"boundary")
            self.assertEqual(
                self.finish(capture),
                {
                    "state": "withheld",
                    "reason": "protected_body_framing",
                    "captured_bytes": 0,
                    "observed_bytes": 14,
                },
            )
            open_writer.assert_not_called()

    def test_multipart_files_preserve_framing_and_fingerprint_fields(self):
        prefix = (
            b'--bound\r\nContent-Disposition: form-data; name="attachment"; '
            b'filename="a.bin"\r\nContent-Type: application/octet-stream\r\n'
            b"\r\n\x00\xffabc\r\n"
        )
        suffix = (
            b'--bound\r\nContent-Disposition: form-data; name="recovery_code"\r\n'
            b"\r\nsynthetic-secret\r\n--bound--\r\n"
        )
        raw = prefix + suffix
        expected = raw.replace(
            b"synthetic-secret", self.policy.fingerprint(b"synthetic-secret").encode()
        )
        for charset in ("", "; charset=UTF-8", '; charset="UTF8"'):
            with self.subTest(charset=charset):
                capture = self.make('multipart/form-data; boundary="bound"' + charset)
                for start in range(0, len(raw), 3):
                    capture.feed(raw[start : start + 3])
                result = self.finish(capture)
                self.assertEqual(result["state"], "complete")
                self.assertEqual(self.read(), expected)
                self.assertEqual(result["observed_bytes"], len(raw))
                self.assertEqual(result["captured_bytes"], len(expected))
                self.erase(self.uid)

    def test_multipart_mixed_scheme_and_nested_password_fields(self):
        url = "  hTTps://example.test/invitations/synthetic-token/\t"
        raw = (
            b'--b\r\nContent-Disposition: form-data; name="url"\r\n\r\n'
            + url.encode()
            + b'\r\n--b\r\nContent-Disposition: form-data; name="next"\r\n\r\n'
            + b"  ?token=synthetic-query  "
            + b'\r\n--b\r\nContent-Disposition: form-data; name="token[password]"\r\n'
            b"\r\nsynthetic-password\r\n--b--\r\n"
        )
        capture = self.make("multipart/form-data; boundary=b")
        capture.feed(raw)
        self.assertEqual(self.finish(capture)["state"], "complete")
        self.assertEqual(
            self.read(),
            raw.replace(url.encode(), self.policy.target(url).encode())
            .replace(
                b"synthetic-query", self.policy.fingerprint("synthetic-query").encode()
            )
            .replace(b"synthetic-password", b"[redacted]"),
        )

    def test_malformed_or_interrupted_multipart_is_withheld(self):
        prefix = (
            b'--bound\r\nContent-Disposition: form-data; name="recovery_code"\r\n\r\n'
        )
        for ending, complete in (
            (b"known-secret", False),
            (b"known-secret--bound--\r\n", True),
        ):
            capture = self.make("multipart/form-data; boundary=bound")
            capture.feed(prefix + ending)
            self.assertEqual(
                self.finish(capture, complete=complete)["state"], "withheld"
            )
            self.assertEqual(list(self.directory.iterdir()), [])

    def test_multipart_password_header_protected_before_write(self):
        marker = b"synthetic-part-password"
        raw = (
            b"--example\r\n"
            b'Content-Disposition: form-data; name="part"; filename="f"\r\n'
            b"X-Password: " + marker + b"\r\n\r\nfile-contents\r\n--example--\r\n"
        )
        capture = self.make("multipart/form-data; boundary=example")
        capture.feed(raw)
        self.assertEqual(self.finish(capture)["state"], "complete")
        self.assertEqual(self.read(), raw.replace(marker, b"[redacted]"))

    def test_failed_event_handoff_removes_file_and_encoding_is_withheld(self):
        capture = self.make("text/plain")
        capture.feed(b"test")
        self.assertEqual(self.finish(capture, accept=False)["state"], "complete")
        self.assertEqual(list(self.directory.iterdir()), [])
        capture = self.make("application/json", encoding="gzip")
        capture.feed(b"test")
        self.assertEqual(self.finish(capture)["state"], "withheld")
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_stalled_disk_returns_one_unavailable_event_and_no_late_file(self):
        release = threading.Event()
        fsync = os.fsync

        def stalled(fd):
            release.wait(5)
            return fsync(fd)

        callbacks = []
        done = threading.Event()
        with (
            patch.object(bodies.os, "fsync", side_effect=stalled),
            patch.object(bodies, "PUBLISH_SECONDS", 0.02),
        ):
            capture = self.make("text/plain")
            capture.feed(b"body")
            capture.finish(True, lambda data: (callbacks.append(data), done.set()))
            try:
                self.assertTrue(done.wait(2))
                self.assertEqual(callbacks[0]["state"], "unavailable")
            finally:
                release.set()
            self.assertTrue(bodies.drain_body_writers())
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_offline_orphan_check_excludes_active_web_producer(self):
        capture = self.make("text/plain")
        capture.feed(b"body")
        self.finish(capture)
        with self.assertRaises(BlockingIOError), bodies.offline_body_directory():
            self.fail("Expected active producer to exclude cleanup")
        self._release_capture_directory()
        with bodies.offline_body_directory() as fd:
            candidates = []

            def keep_all(batch):
                candidates.extend(batch)
                return []

            self.assertEqual(bodies.clean_orphan_files(fd, keep_all, 100), 0)
        self.assertEqual(candidates, [(self.uid, "body")])

    def test_streamed_multipart_file_larger_than_event_spool(self):
        chunk = bytes(range(256)) * 1024
        digest = hashlib.sha256()
        capture = self.make("multipart/form-data; boundary=large-file")
        header = (
            b'--large-file\r\nContent-Disposition: form-data; name="upload"; '
            b'filename="sample.bin"\r\nContent-Type: application/octet-stream\r\n\r\n'
        )
        capture.feed(header)
        digest.update(header)
        for _ in range(257):
            # Pace the HTTP source while letting disk drain, as on a real stream.
            while capture.queued_bytes >= 2 * 1024 * 1024 and not capture.failure:
                time.sleep(0.001)
            capture.feed(chunk)
            digest.update(chunk)
        ending = b"\r\n--large-file--\r\n"
        capture.feed(ending)
        digest.update(ending)
        result = self.finish(capture)
        self.assertEqual(result["state"], "complete")
        self.assertGreater(result["captured_bytes"], 64 * 1024 * 1024)
        with bodies.open_body(self.uid) as file:
            self.assertEqual(
                hashlib.file_digest(file, "sha256").digest(), digest.digest()
            )
