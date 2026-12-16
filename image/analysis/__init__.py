import re

MIN_OCR_WORD_SCORE = 80
MIN_PLATE_LIKENESS = 50

# A single, short registration line. Never collapse "B or 8" to "BOR8".
PLATE_LINE = r"^(?!.+[ -][Oo][Rr][ -])[A-Za-z0-9](?:[ -]?[A-Za-z0-9]){2,11}$"


def plate_key(text):
    if not isinstance(text, str) or not re.fullmatch(PLATE_LINE, text):
        return ""
    return text.upper().replace(" ", "").replace("-", "")
