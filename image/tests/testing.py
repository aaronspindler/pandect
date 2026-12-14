"""Synthetic JPEG exports for image regression tests and browser journeys."""

import io

from PIL import Image, ImageDraw, ImageFont


def qr_label(payload="EXHIBIT-042"):
    """A QR-only exhibit tag with four white modules around the symbol."""
    import cv2
    import numpy as np

    grid = cv2.QRCodeEncoder_create().encode(payload)
    return np.kron(
        np.pad(grid, 2, constant_values=255), np.ones((8, 8), dtype=np.uint8)
    )


def qr_image(pixels, fmt="PNG"):
    stream = io.BytesIO()
    Image.fromarray(pixels).save(stream, format=fmt, quality=76)
    return stream.getvalue()


def plate_scene(*, angle=8, distractors=False):
    """Fictional plate in a larger scene, with a separate header and frame."""
    background = "#303844"
    with Image.new("RGB", (2400, 1600), background) as scene:
        if distractors:
            draw = ImageDraw.Draw(scene)
            for box in (
                (100, 100, 700, 300),
                (1000, 100, 1600, 300),
                (1700, 500, 2300, 700),
                (100, 1100, 700, 1300),
            ):
                draw.rectangle(box, fill="white", outline="black", width=6)
        with Image.new("RGB", (440, 180), "white") as panel:
            draw = ImageDraw.Draw(panel)
            draw.rectangle((0, 0, 439, 179), outline="black", width=6)
            draw.text(
                (150, 12),
                "SYNTHETIC",
                fill="navy",
                font=ImageFont.load_default(size=18),
            )
            draw.text(
                (35, 57), "TEST 482", fill="navy", font=ImageFont.load_default(size=64)
            )
            draw.text(
                (125, 151),
                "FICTIONAL PLATE",
                fill="black",
                font=ImageFont.load_default(size=16),
            )
            panel = panel.rotate(
                angle,
                expand=True,
                resample=Image.Resampling.BICUBIC,
                fillcolor=background,
            )
            scene.paste(panel, (1000, 750))
        stream = io.BytesIO()
        scene.save(stream, format="JPEG", quality=95)
        return stream.getvalue()


def plate_reply(text="TEST 482", *, partial=False, alternatives=(), clue=""):
    """Script a vision response independently of the local region detector."""
    return {
        "text": text,
        "partial": partial,
        "alternatives": list(alternatives),
        "jurisdiction_clue": clue,
    }


def plate_fixture(kind):
    """Change one known panel or replace it with a negative control."""
    from PIL import ImageFilter

    if kind in ("straight", "tilted", "steep"):
        return plate_scene(angle={"straight": 0, "tilted": 8, "steep": 40}[kind])
    frame = Image.open(io.BytesIO(plate_scene(angle=0)))
    draw = ImageDraw.Draw(frame)
    if kind == "cropped":
        frame = frame.crop((0, 0, 1220, 1600))
    elif kind == "blurred":
        frame = frame.filter(ImageFilter.GaussianBlur(6))
    elif kind == "partial":
        draw.rectangle((1244, 785, 1420, 896), fill="white")
    elif kind == "unreadable":
        draw.rectangle((1010, 790, 1420, 890), fill="white")
        for x in range(1040, 1370, 48):
            draw.ellipse((x, 808, x + 25, 868), fill="navy")
    elif kind == "no plate":
        frame = Image.new("RGB", (2400, 1600), "#303844")
    elif kind in ("blank panel", "sign", "ambiguous"):
        draw.rectangle((1000, 750, 1439, 929), fill="white", outline="black", width=6)
        line = {"sign": "EXIT ONLY", "ambiguous": "TEST 4B2"}.get(kind, "")
        font = ImageFont.load_default(size=64)
        draw.text((1035, 807), line, fill="navy", font=font)
        if kind == "ambiguous":
            # Blend just the B and 8. Keep a fictional clue in the crop.
            letter = frame.crop((1238, 807, 1283, 881))
            digit = Image.new("RGB", letter.size, "white")
            ImageDraw.Draw(digit).text((0, 0), "8", fill="navy", font=font)
            mark = Image.blend(letter, digit, 0.5).filter(ImageFilter.GaussianBlur(1.5))
            frame.paste(mark, (1238, 807))
            draw.text(
                (1340, 847), "NORTH", fill="navy", font=ImageFont.load_default(size=18)
            )
    else:
        raise ValueError(kind)
    stream = io.BytesIO()
    frame.save(stream, format="PNG")
    return stream.getvalue()


def jpeg_bytes(*, size=(1000, 240), multiple_pictures=False):
    with Image.new("RGB", size, "white") as image:
        ImageDraw.Draw(image).text(
            (size[0] // 25, size[1] // 4),
            "PANDECT LOCAL TEXT 12345",
            font=ImageFont.load_default(size=size[0] // 21),
            fill="black",
        )
        stream = io.BytesIO()
        if multiple_pictures:
            with Image.new("RGB", (32, 24), "gray") as auxiliary:
                image.save(stream, format="MPO", append_images=[auxiliary])
        else:
            image.save(stream, format="JPEG", progressive=True)
        return stream.getvalue()


def printed_layout(kind):
    """Draw each word at a known location and return its normalized ink box."""
    width, height = 1050, 600
    photo = kind == "page"
    image = Image.new("RGB", (width, height), "#aaa9a5" if photo else "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=34)
    boxes = {}

    def write(x, y, phrase):
        for word in phrase.split():
            draw.text((x, y), word, font=font, fill="#121212")
            left, top, right, bottom = draw.textbbox((x, y), word, font=font)
            if photo:
                top += left / 80
                bottom += right / 80
            boxes[word] = (left / width, top / height, right / width, bottom / height)
            x += draw.textlength(word + " ", font=font)

    if kind == "chat":
        for x, y, person, stamp, body in (
            (65, 70, "Morgan", "09:15", "Bring the binder"),
            (265, 255, "Riley", "09:16", "Meet at noon"),
        ):
            draw.rounded_rectangle(
                (x - 12, y - 10, x + 420, y + 104), 12, fill="#f1f4f5"
            )
            write(x, y, f"{person}  {stamp}")
            write(x, y + 51, body)
    elif kind == "receipt":
        write(70, 40, "Stationery")
        for number, (name, price) in enumerate(
            (("Pencils", "$3.50"), ("Folders", "$8.25"), ("Paper", "$2.40"))
        ):
            write(70, 140 + 65 * number, name)
            write(565, 140 + 65 * number, price)
    elif kind == "form":
        write(65, 60, "Registration")
        for y, label, value in (
            (155, "Name:", "River Hall"),
            (232, "City:", "Toronto"),
        ):
            write(65, y, label)
            write(315, y, value)
    elif kind == "columns":
        for y, left, right in ((160, "Morning", "East"), (220, "Evening", "West")):
            write(60, y, left)
            write(560, y, right)
    elif photo:
        draw.rectangle((42, 26, 1008, 554), fill="#fffefa")
        write(90, 80, "Station report")
        write(90, 175, "Morning trains arrived early.")
        write(90, 225, "Passengers used another platform.")
        image = image.transform(
            image.size,
            Image.Transform.AFFINE,
            (1, 0, 0, -1 / 80, 1, 0),
            resample=Image.Resampling.BICUBIC,
            fillcolor="#aaa9a5",
        )
    stream = io.BytesIO()
    image.save(stream, format="JPEG" if photo else "PNG")
    return stream.getvalue(), boxes
