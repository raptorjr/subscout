"""Subtitle language detection from Radarr/Sonarr media info, NZBGeek 'subs' attributes and release names."""
import re

# Canonical code -> tokens that mean that language
LANG_TOKENS = {
    "sv": {"sv", "swe", "swedish", "svenska", "svensk"},
    "no": {"no", "nor", "nob", "nno", "nb", "nn", "norwegian", "norsk", "bokmal", "bokmål", "nynorsk"},
    "da": {"da", "dan", "danish", "dansk"},
    "fi": {"fi", "fin", "finnish", "suomi"},
    "en": {"en", "eng", "english"},
}
LANG_NAMES = {"sv": "Swedish", "no": "Norwegian", "da": "Danish", "fi": "Finnish", "en": "English"}

_TOKEN_TO_CODE = {t: c for c, toks in LANG_TOKENS.items() for t in toks}
_SPLIT = re.compile(r"[\s,;/|\-–]+")


def parse_language_list(value: str | None) -> set[str]:
    """Parse 'English / Swedish', 'eng/swe/nor', 'English - French - Swedish' etc. into canonical codes."""
    if not value:
        return set()
    out = set()
    for tok in _SPLIT.split(value.lower()):
        tok = tok.strip("()[]. ")
        if tok in _TOKEN_TO_CODE:
            out.add(_TOKEN_TO_CODE[tok])
    return out


# Release-name tags. Values: codes that are (probably) present, and whether that's a guess.
_NAME_TAGS = [
    (re.compile(r"(?i)(?:^|[.\s_\-\[])(swesub|swesubs|swe\.?sub|svensub)(?:$|[.\s_\-\]])"), {"sv"}, False),
    (re.compile(r"(?i)(?:^|[.\s_\-\[])(norsub|norsubs|nor\.?sub|nosub)(?:$|[.\s_\-\]])"), {"no"}, False),
    (re.compile(r"(?i)(?:^|[.\s_\-\[])(nordic|scandi|scandinavian)(?:$|[.\s_\-\]])"), {"sv", "no"}, False),
    (re.compile(r"(?i)(?:^|[.\s_\-\[])(multi\.?subs?|multisubs?)(?:$|[.\s_\-\]])"), {"sv", "no", "en"}, True),
]


def parse_release_name(title: str) -> tuple[set[str], bool]:
    """Return (codes, is_guess) based on tags in a release title."""
    sure: set[str] = set()
    maybe: set[str] = set()
    for rx, c, g in _NAME_TAGS:
        if rx.search(title or ""):
            (maybe if g else sure).update(c)
    if sure:
        return sure, False
    return maybe, bool(maybe)


def classify(codes: set[str]) -> str:
    """'nordic' (sv/no present), 'english' (only en of the wanted ones), 'none'."""
    if codes & {"sv", "no"}:
        return "nordic"
    if "en" in codes:
        return "english"
    return "none"


_GROUP_RX = re.compile(r"-([A-Za-z0-9]+)(?:\[[^\]]*\])?(?:\.(?:mkv|mp4|avi|nzb))?$")


def release_group(title: str) -> str | None:
    m = _GROUP_RX.search((title or "").strip())
    return m.group(1) if m else None


def names(codes) -> str:
    order = ["sv", "no", "da", "fi", "en"]
    return ", ".join(LANG_NAMES[c] for c in order if c in codes)
