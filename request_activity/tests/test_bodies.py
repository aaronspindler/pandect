import hashlib
import json
import os
import tempfile
import threading
import time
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

    def test_empty_unread_partial_and_delete(self):
        self.assertEqual(self.finish(self.make(""), complete=False)["state"], "unread")
        self.assertEqual(self.finish(self.make(""))["state"], "empty")
        capture = self.make("application/octet-stream")
        capture.feed(b"partial-data")
        result = self.finish(capture, complete=False)
        self.assertEqual(result["state"], "partial")
        self.assertEqual(result["captured_bytes"], len(self.read()))
        bodies.delete_body(self.uid)
        bodies.delete_body(self.uid)
        with self.assertRaises(FileNotFoundError):
            self.read()

    def test_bodies_are_private_and_not_interpreted_as_paths(self):
        capture = self.make("application/octet-stream")
        capture.feed(b"123")
        self.assertEqual(self.finish(capture)["state"], "complete")
        result_path = self.directory / f"{self.uid}.body"
        self.assertEqual(result_path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(ValueError):
            bodies.open_body("../other")
        result_path.unlink()
        result_path.symlink_to(self.directory / "other")
        with self.assertRaises(OSError):
            bodies.open_body(self.uid)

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
                bodies.delete_body(self.uid)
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
                bodies.delete_body(self.uid)

    def test_multipart_mixed_scheme_and_nested_password_fields(self):
        url = "hTTps://example.test/invitations/synthetic-token/"
        raw = (
            b'--b\r\nContent-Disposition: form-data; name="url"\r\n\r\n'
            + url.encode()
            + b'\r\n--b\r\nContent-Disposition: form-data; name="token[password]"\r\n'
            b"\r\nsynthetic-password\r\n--b--\r\n"
        )
        capture = self.make("multipart/form-data; boundary=b")
        capture.feed(raw)
        self.assertEqual(self.finish(capture)["state"], "complete")
        self.assertEqual(
            self.read(),
            raw.replace(url.encode(), self.policy.target(url).encode()).replace(
                b"synthetic-password", b"[redacted]"
            ),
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
        with self.assertRaises(BlockingIOError), bodies.orphan_candidates():
            self.fail("Expected active producer to exclude cleanup")
        self._release_capture_directory()
        with bodies.orphan_candidates() as ids:
            self.assertEqual(list(ids), [self.uid])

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
