"""Player-name normalization and fuzzy matching."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz, process

_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_NON_ALNUM = re.compile(r"[^a-z0-9 ]+")
_TEAM_TAG = re.compile(r"\s*\([^)]*\)\s*$")


def normalize_name(name: str) -> str:
    """'Luka Dončić' -> 'luka doncic'; 'C.J. Stroud' -> 'cj stroud'; drops Jr/III."""
    name = _TEAM_TAG.sub("", name)  # Bovada: "Cole Caufield (MTL)"
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    s = s.lower().replace(".", "").replace("'", "").replace("’", "").replace("-", " ")
    s = _NON_ALNUM.sub(" ", s)
    parts = [p for p in s.split() if p not in _SUFFIXES]
    return " ".join(parts)


@dataclass(frozen=True)
class NameMatch:
    candidate: str      # original book spelling
    score: float        # 0-100
    via: str            # exact | alias | fuzzy


class NameMatcher:
    """Match a PrizePicks name against the book names seen for one event."""

    def __init__(self, aliases: dict[str, str] | None = None, threshold: int = 90):
        # aliases: normalized PP name -> book name (any spelling)
        self.aliases = {normalize_name(k): v for k, v in (aliases or {}).items()}
        self.threshold = threshold

    def match(self, pp_name: str, book_names: list[str]) -> NameMatch | None:
        if not book_names:
            return None
        norm_to_orig = {normalize_name(b): b for b in book_names}
        key = normalize_name(pp_name)
        if key in self.aliases:
            target = normalize_name(self.aliases[key])
            if target in norm_to_orig:
                return NameMatch(norm_to_orig[target], 100.0, "alias")
        if key in norm_to_orig:
            return NameMatch(norm_to_orig[key], 100.0, "exact")
        best = process.extractOne(key, list(norm_to_orig), scorer=fuzz.token_sort_ratio)
        if best and best[1] >= self.threshold:
            # Guard against same-surname teammates (e.g. "Jalen Williams" vs "Jaylin Williams"):
            # require the first initial to agree.
            if best[0][:1] == key[:1]:
                return NameMatch(norm_to_orig[best[0]], float(best[1]), "fuzzy")
        return None
