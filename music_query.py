"""Normalise natural Persian search prompts into music catalogue queries."""
import re
import unicodedata


_ARABIC_CHARACTERS = str.maketrans({
    "ي": "ی",
    "ى": "ی",
    "ك": "ک",
    "ۀ": "ه",
    "ة": "ه",
    "ـ": "",
})

_PREFIXES = (
    "لطفاً", "لطفا", "میشه", "می‌شه", "می شه", "میخوام", "می‌خوام",
    "پخش کن", "پخش", "اجرا کن", "اجرا", "بذار", "بگذار", "بزن",
    "بفرست", "بیار", "پیدا کن", "جست‌وجو کن", "جستجو کن",
    "جست‌وجو", "جستجو", "بگرد", "یه آهنگ از", "یک آهنگ از",
    "آهنگ از", "موزیک از", "موسیقی از", "ترانه از",
    "یه آهنگ", "یک آهنگ", "آهنگ", "موزیک", "موسیقی", "ترانه",
)

_SUFFIXES = (
    "را پخش کن", "رو پخش کن", "پخش کن",
    "را اجرا کن", "رو اجرا کن", "اجرا کن",
)

_EDGE_PUNCTUATION = " \t\r\n:،.!؟?؛«»()[]{}"


def normalize_music_query(value):
    """Remove common Persian playback instructions without changing the song name."""
    if not isinstance(value, str):
        return ""

    value = unicodedata.normalize("NFKC", value).translate(_ARABIC_CHARACTERS)
    value = "".join(
        character
        for character in value
        if unicodedata.category(character) != "Mn"
    )
    query = re.sub(r"\s+", " ", value).strip(_EDGE_PUNCTUATION).strip()

    # Strip only leading, whole-word commands so artist/title words are preserved.
    for _ in range(6):
        matched = False
        for prefix in _PREFIXES:
            if query.startswith(prefix) and (
                len(query) == len(prefix) or query[len(prefix)].isspace()
            ):
                query = query[len(prefix):].lstrip(_EDGE_PUNCTUATION).strip()
                matched = True
                break
        if not matched:
            break

    for suffix in _SUFFIXES:
        marker = " " + suffix
        if query.endswith(marker):
            query = query[:-len(marker)].rstrip(_EDGE_PUNCTUATION).strip()
            break

    return query[:100]



def is_persian_query(value):
    """Return True when the query contains Persian/Arabic-script characters."""
    return isinstance(value, str) and any("\u0600" <= char <= "\u06FF" for char in value)
