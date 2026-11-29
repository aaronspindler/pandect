import base64
import io

from django.test import SimpleTestCase
from PIL import Image, ImageDraw, ImageFont

from core.parsers import run_parser
from image.analysis.chat_parser import parse

CHAT_SIZE = (380, 820)


def chat_image(*, dark=False, green=False, right=True):
    image = Image.new("RGB", CHAT_SIZE, "black" if dark else "white")
    draw = ImageDraw.Draw(image)
    left_fill = "#252528" if dark else "#e4e4e9"
    draw.rounded_rectangle((20, 180, 246, 234), 16, fill=left_fill)
    draw.text((35, 199), "Test incoming", fill="white" if dark else "black")
    if right:
        draw.rounded_rectangle(
            (106, 254, 359, 314), 16, fill="#29c44f" if green else "#1987f6"
        )
        draw.text((121, 276), "Test outgoing", fill="white")
    return image


def png(image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def pixels(region, size=CHAT_SIZE):
    width, height = size
    return tuple(
        round(value * dimension)
        for value, dimension in zip(region, (width, height, width, height), strict=True)
    )


class ChatBubbleParserTests(SimpleTestCase):
    def test_recovers_both_sides_and_source_rectangles_in_both_themes(self):
        for dark, green in ((True, False), (False, False), (False, True)):
            with self.subTest(dark=dark, green=green):
                result = parse(
                    "chat_bubbles", png(chat_image(dark=dark, green=green)), {}
                )
                self.assertEqual(
                    (result["prepared_width"], result["prepared_height"]), CHAT_SIZE
                )
                self.assertEqual(
                    [row["side"] for row in result["bubbles"]], ["left", "right"]
                )
                self.assertFalse(result["geometry_partial"])
                self.assertTrue(all(not row["partial"] for row in result["bubbles"]))
                self.assert_regions(result, ((20, 180, 247, 235), (106, 254, 360, 315)))
                with Image.open(io.BytesIO(base64.b64decode(result["sheet"]))) as sheet:
                    self.assertEqual(sheet.format, "JPEG")
                    self.assertFalse(sheet.getexif())
                    self.assertTrue(all(side <= 2048 for side in sheet.size))

    def assert_regions(self, result, expected):
        for region, bounds in zip(result["bubbles"], expected, strict=True):
            for actual, target in zip(pixels(region["region"]), bounds, strict=True):
                self.assertLessEqual(abs(actual - target), 2)

    def test_preserves_preview_orientation_through_parser_subprocess(self):
        rotated = chat_image(dark=True).transpose(Image.Transpose.ROTATE_90)
        orientation = Image.Exif()
        orientation[274] = 6
        buffer = io.BytesIO()
        rotated.save(buffer, format="JPEG", exif=orientation, quality=96)
        result = run_parser("chat_bubbles", buffer.getvalue())
        self.assertEqual(
            (result["prepared_width"], result["prepared_height"]), CHAT_SIZE
        )
        self.assert_regions(result, ((20, 180, 247, 235), (106, 254, 360, 315)))
        with Image.open(io.BytesIO(base64.b64decode(result["image"]))) as preview:
            self.assertFalse(preview.getexif())

    def test_recovers_bubble_separated_from_header_and_holds_clipped_edge(self):
        image = Image.new("RGB", CHAT_SIZE, "black")
        draw = ImageDraw.Draw(image)
        fill = "#252528"
        draw.rounded_rectangle((20, 70, 243, 131), 16, fill=fill)
        draw.rounded_rectangle((20, 146, 243, 197), 16, fill=fill)
        draw.rounded_rectangle((161, 107, 232, 159), 16, fill=fill)
        draw.rounded_rectangle((106, 246, 359, 305), 16, fill="#1987f6")
        draw.rounded_rectangle((30, 746, 66, 782), 16, fill=fill)
        draw.rounded_rectangle((20, 793, 155, 838), 16, fill=fill)
        result = parse("chat_bubbles", png(image), {})
        self.assertEqual(
            [row["side"] for row in result["bubbles"]], ["left", "right", "left"]
        )
        self.assertEqual(
            [row["partial"] for row in result["bubbles"]], [False, False, True]
        )
        self.assertTrue(result["geometry_partial"])
        top = pixels(result["bubbles"][0]["region"])
        self.assertTrue(130 <= top[1] <= 147)
        self.assertEqual(pixels(result["bubbles"][-1]["region"])[3], CHAT_SIZE[1])

    def test_omitted_header_bubble_marks_coverage_partial(self):
        image = chat_image(dark=True)
        ImageDraw.Draw(image).rounded_rectangle((20, 28, 222, 80), 16, fill="#252528")
        result = parse("chat_bubbles", png(image), {})
        self.assertTrue(result["geometry_partial"])
        self.assert_regions(result, ((20, 180, 247, 235), (106, 254, 360, 315)))

    def test_keeps_oriented_image_for_unidentified_layouts(self):
        result = parse("chat_bubbles", png(chat_image(right=False)), {})
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["bubbles"], [])
        self.assertNotIn("sheet", result)
        self.assertIn("image", result)

    def test_recovers_whatsapp_bubbles_against_light_and_dark_wallpaper(self):
        for background, incoming, outgoing in (
            ("#eee7e0", "#ffffff", "#d9fdd3"),
            ("#0b141a", "#202c33", "#005c4b"),
        ):
            with self.subTest(background=background):
                image = Image.new("RGB", CHAT_SIZE, background)
                draw = ImageDraw.Draw(image)
                draw.rounded_rectangle((16, 188, 267, 239), 11, fill=incoming)
                draw.rounded_rectangle((110, 264, 365, 316), 11, fill=outgoing)
                result = parse("chat_bubbles", png(image), {"app": "whatsapp"})
                self.assertEqual(
                    [row["side"] for row in result["bubbles"]], ["left", "right"]
                )
                self.assert_regions(result, ((16, 188, 268, 240), (110, 264, 366, 317)))

    def test_detects_instagram_and_messenger_after_the_avatar_gutter(self):
        for app, outgoing in (("instagram", "#763df2"), ("messenger", "#0084ff")):
            with self.subTest(app=app):
                image = Image.new("RGB", CHAT_SIZE, "white")
                draw = ImageDraw.Draw(image)
                draw.ellipse((11, 214, 34, 237), fill="#999999")
                draw.rounded_rectangle((56, 188, 260, 239), 22, fill="#efefef")
                draw.rounded_rectangle((110, 264, 365, 316), 22, fill=outgoing)
                result = parse("chat_bubbles", png(image), {"app": app})
                self.assertEqual(
                    [row["side"] for row in result["bubbles"]], ["left", "right"]
                )
                self.assert_regions(result, ((56, 188, 261, 240), (110, 264, 366, 317)))

    def test_snapchat_anchors_plain_and_saved_rows_at_the_same_left_edge(self):
        image = Image.new("RGB", CHAT_SIZE, "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((19, 186, 361, 228), fill="#eaeaea")
        draw.rectangle((19, 186, 22, 228), fill="#ff3555")
        draw.rectangle((19, 264, 22, 306), fill="#05a6ff")
        draw.text((28, 198), "Can you bring the packet?", fill="black")
        draw.text((28, 277), "Sure, I can bring it.", fill="black")
        result = parse("chat_bubbles", png(image), {"app": "snapchat"})
        self.assertEqual(
            [row["side"] for row in result["bubbles"]], ["unknown", "unknown"]
        )
        self.assertFalse(result["geometry_partial"])
        self.assert_regions(result, ((19, 186, 365, 229), (19, 264, 115, 307)))

    def test_unaligned_snapchat_rails_use_the_full_image(self):
        image = Image.new("RGB", CHAT_SIZE, "white")
        draw = ImageDraw.Draw(image)
        draw.rectangle((19, 186, 22, 228), fill="#ff3555")
        draw.rectangle((42, 264, 45, 306), fill="#05a6ff")
        draw.text((28, 198), "Can you bring the packet?", fill="black")
        draw.text((51, 277), "Sure, I can bring it.", fill="black")
        result = parse("chat_bubbles", png(image), {"app": "snapchat"})
        self.assertEqual(result["bubbles"], [])
        self.assertNotIn("sheet", result)

    def test_snapchat_keeps_a_single_glyph_between_other_messages(self):
        for text in ("?", "."):
            with self.subTest(text=text):
                image = Image.new("RGB", CHAT_SIZE, "white")
                draw = ImageDraw.Draw(image)
                font = ImageFont.load_default(size=14)
                for top, value, color in (
                    (186, "Can you bring the packet?", "#ff3555"),
                    (264, text, "#05a6ff"),
                    (344, "Please leave it by the door.", "#ff3555"),
                ):
                    draw.rectangle((19, top, 22, top + 38), fill=color)
                    draw.text((29, top + 10), value, font=font, fill="black")
                result = parse("chat_bubbles", png(image), {"app": "snapchat"})
                self.assertEqual(len(result["bubbles"]), 3)
                glyph = pixels(result["bubbles"][1]["region"])
                text_right = draw.textbbox((29, 274), text, font)[2]
                self.assertEqual(glyph[:2], (19, 264))
                self.assertGreaterEqual(glyph[2], text_right)
