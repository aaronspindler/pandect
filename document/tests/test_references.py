"""Small, synthetic top-level messages and IPED FileList records."""

import csv
import io

from django.test import SimpleTestCase

from core.parsers import run_parser
from document.email_parser import reference_headers
from document.iped_parser import inventory


def message(identifier, fields="", body="Plain text"):
    return (
        f"Subject: Re: <irrelevant@example.test>\r\nMessage-ID: <{identifier}@test>\r\n"
        f"{fields}\r\n{body}"
    ).encode()


def iped_row(label, name="test.txt", *, size="", md5="", sha1="", track="", path=""):
    return [
        name,
        '=HYPERLINK("https://example.test/", "open")',
        size,
        "txt",
        label,
        "",
        md5,
        sha1,
        "false",
        "false",
        "",
        "",
        "",
        path,
        track,
    ]


def iped_csv(*rows, portuguese=False):
    header = (
        "Nome Atalho Tamanho Ext Marcador Categoria MD5 SHA1 Deletado Recuperado "
        "Acesso Modificação Criação Caminho TrackId"
        if portuguese
        else "Name Link Size Extension Bookmark Category MD5 SHA1 Deleted "
        "Carved Accessed Modified Created Path TrackId"
    )
    output = io.StringIO()
    writer = csv.writer(
        output, delimiter=";" if portuguese else ",", quoting=csv.QUOTE_ALL
    )
    writer.writerow(header.split())
    writer.writerows(rows)
    return output.getvalue().encode("utf-8-sig")


class ReferenceParserTests(SimpleTestCase):
    def test_raw_folded_references_in_the_preview_only(self):
        fields = (
            "In-Reply-To: <A.1@Test> <a.1@test>\r\nREFERENCES:\r\n\t<older@test>\r\n"
        )
        raw = message("first", fields, "Message-ID: <body@test>")
        parsed = run_parser("email_references", raw)
        self.assertEqual(parsed["issues"], [])
        own, parents, thread = parsed["fields"]
        self.assertEqual(own["ids"], ["<first@test>"])
        self.assertEqual(parents["ids"], ["<A.1@Test>", "<a.1@test>"])
        self.assertEqual(
            thread,
            {
                "header": "References",
                "line_start": 4,
                "line_end": 5,
                "raw_header": "REFERENCES:\r\n\t<older@test>",
                "ids": ["<older@test>"],
            },
        )
        original = run_parser("document", raw, options={"email": True})
        self.assertNotIn("In-Reply-To", original["email_manifest"]["headers"])
        preview = run_parser(
            "document_preview", raw, options={"email": True, "reference_line": 4}
        )
        self.assertIn("In-Reply-To", preview["email_manifest"]["headers"])
        self.assertEqual(preview["reference_fields"], parsed["fields"])

    def test_no_recovery_from_repeats_incomplete_or_unsupported_syntax(self):
        for data in (
            b"Subject: test\r\n\r\nMessage-ID: <body@test>",
            b"Message-ID: <a@test> <b@test>\n\n",
            b"Message-ID: <bad..dot@test>\n\n",
            b"Message-ID: <a@test>\nmessage-id: <b@test>\n\n",
            b"In-reply-to: <a@test>\nIn-reply-to: <a@test>\n\n",
            b"Missing colon\nMessage-ID: <ok@test>\n\n",
            b"Message-ID: <one@test>\nMissing end",
            b"Message-ID: \xff\x00\n\n",
            b"References: " + b"<one@test> " * 17 + b"\n\n",
            b"Message-ID: " + b"x" * 1024 + b"\n\n",
            b"References: <a@test>\n" * 9 + b"\n",
            b"X: " + b"x" * 65537 + b"\nMessage-ID: <id@test>\n\n",
        ):
            with self.subTest(sample=data[:60]):
                parsed = reference_headers(data)
                self.assertTrue(parsed["issues"])
                self.assertFalse(any(field["ids"] for field in parsed["fields"]))

    def test_both_locales_retain_literal_data_and_discard_links(self):
        entry = iped_row(
            "Exhibit B", '="name,quoted"', path='../../";<script>', track="ABC"
        )
        for portuguese in (True, False):
            parsed = run_parser(
                "exhibit_inventory", iped_csv(entry, portuguese=portuguese)
            )
            self.assertEqual(
                parsed["columns"][4], "Marcador" if portuguese else "Bookmark"
            )
            (row,) = parsed["rows"]
            self.assertEqual(
                row,
                {
                    "line": 2,
                    "name": entry[0],
                    "size": "",
                    "md5": "",
                    "sha1": "",
                    "path": entry[13],
                    "track": "ABC",
                    "bookmark": "Exhibit B",
                },
            )
            self.assertNotIn("HYPERLINK", str(parsed))

    def test_export_profile_and_limits(self):
        valid = iped_row("Exhibit A")
        for data in (
            b"",
            b"\xff",
            b"\0",
            iped_csv(valid).replace(b'"SHA1"', b'"SHA256"'),
            iped_csv(valid).replace(b",", b";"),
            iped_csv(*([valid] * 129)),
            b"x" * (256 * 1024 + 1),
            iped_csv(iped_row("B\nC"), valid),
            iped_csv(valid) + b'"unfinished',
        ):
            self.assertIn("issue", inventory(data))
        partial = inventory(
            iped_csv(
                valid[:-1],
                iped_row("B", size="-1"),
                iped_row("B", md5="x" * 32),
                iped_row("B", sha1="123"),
                iped_row("C", path="x" * 1025),
                valid,
            )
        )
        self.assertTrue(all(row.get("issue") for row in partial["rows"][:-1]))
        self.assertEqual(partial["rows"][-1]["line"], 7)
