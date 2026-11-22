"""Corrects typical OCR letter confusions using a word-frequency list.

Tesseract confuses some letter pairs that differ by a few pixels, e.g. Hebrew ד/ר and ה/ח. A word that is
(almost) never used, but becomes a common word when such a letter is swapped, is almost certainly an OCR
error. Words that are themselves common are never changed, even when a swap would give a more common word,
because only the context can tell (ער "awake" vs. עד "until").
"""

from __future__ import annotations

import logging
import re
import urllib.request
from functools import lru_cache
from itertools import product
from pathlib import Path

from . import config

log = logging.getLogger(__name__)

# Letter pairs Tesseract confuses, per language.
CONFUSIONS: dict[str, list[tuple[str, str]]] = {
    "he": [("ד", "ר"), ("ה", "ח"), ("ב", "כ")],
}

# Letters Tesseract misreads at the end of a word, one way only: ו read as ן (רגלין), ך as ף (שמף), ם and ס for
# each other (ממתקיס, לטפם). The other way round (עדיו -> עדין) would change real words the frequency list
# happens not to know.
FINAL_SWAPS: dict[str, dict[str, str]] = {
    "he": {"ן": "ו", "ף": "ך", "ס": "ם", "ם": "ס"},
}

# Prefix letters a language attaches to words (Hebrew ו/ה/ב/ל/מ/ש/כ and their combinations). A rare word that is
# a known word plus such a prefix (וחצרות = ו + חצרות) is a real word, not an OCR error.
PREFIXES: dict[str, list[str]] = {
    "he": sorted(
        {"ו", "ה", "ב", "ל", "מ", "ש", "כ", "וה", "וב", "ול", "ומ", "וש", "וכ", "שה", "שב", "של", "שמ", "שכ",
         "מה", "כש", "לכש", "וכש", "ושה", "ושב", "ושל", "ומה", "בה", "לה", "כה", "מש", "ומש"},
        key=len,
        reverse=True,
    ),
}

# Word frequencies from OpenSubtitles (github.com/hermitdave/FrequencyWords, CC BY-SA 4.0).
_FREQ_URL = "https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/{0}/{0}_full.txt"

KNOWN_MIN = 5  # a word seen at least this often is a real word and is left alone...
# ...unless it has 4+ letters and the alternative is this many times more common: the frequency list is
# itself built from (partly OCR'd) subtitles and contains common OCR errors a few dozen times.
DWARFED_RATIO = 1000
FIX_MIN = 50  # a replacement must be seen at least this often
MAX_SWAPS = 2  # at most this many confusable letters are changed in one word

# Hebrew books join compound words with a maqaf, a short dash raised to letter height (בהיר־השער, בית־הספר).
# Tesseract reads it as a letter or a sign: בהירדהשער, ביתדהספר, בהיר*השער, גזע"עץ. A rare word that is two
# common words around one of these characters is such a compound.
MAQAF_READINGS: dict[str, str] = {"he": "ד\"*+=י"}
MAQAF = "-"
# When the maqaf was read as a letter (ד, י), that letter may just as well be part of a word: נזדקר is not
# נז-קר, כפותיהם is not כפות-הם. Such a split needs both sides to be real words of 3+ letters or short words
# that are often joined this way (כל-כך, על-פני, אי-שם)...
MAQAF_LETTERS: dict[str, str] = {"he": "די"}
SHORT_COMPOUND_WORDS: dict[str, set[str]] = {
    "he": {"על", "כל", "אי", "לא", "פי", "כך", "מה", "שם", "יד", "בן", "בת", "אל", "עד", "רב", "תת", "בל", "כן",
           "אש", "עץ", "בר", "זה", "גב"},
}
# ...and the word must not be a known word with an ending (מרטיטים = מרטיט + ים).
SUFFIXES: dict[str, list[str]] = {
    "he": ["יהם", "יהן", "ים", "ות", "הם", "הן", "נו", "תי", "ית", "ו", "ה", "ם", "ן", "י", "ך"],
}
# Quotation marks set as ″ come out as two or three marks: '"זהו, כלל.'", "הותקפנו!'' -- a run of quote marks
# is one quotation mark.
_QUOTE_RUN = re.compile(r"[\"'`׳״‘’“”„]{2,}")
_STAR_JOIN = re.compile(r"(?<=[א-ת])[*+](?=[א-ת])")
# ...an opening one as a mark and a yod: 'יכמו, "ינכון (kept only when the word without the yod is a word)...
_OPEN_QUOTE_YOD = re.compile(r"(?:(?<=\s)|^)['\"]י(?P<word>[א-ת]+)", re.MULTILINE)
# ...and a closing one after punctuation as '! or a lone ': הכל.'! אותה!'!
_CLOSE_QUOTE = re.compile(r"(?<=[.!?,;\-])'!?(?=\s|$)", re.MULTILINE)

# Runs of letters, including Hebrew points and the apostrophe/quote characters used inside Hebrew words
# (ג'ונתן, בע"מ), so those words are seen whole and then skipped instead of being fixed in pieces.
_QUOTES = "'\"׳״"
_WORD = re.compile(rf"[\w֑-ׇ{_QUOTES}]+")


def _freq_path(lang: str) -> Path:
    return config.PROJECT_ROOT / "models" / "wordfreq" / f"{lang}.txt"


@lru_cache(maxsize=4)
def load_frequencies(lang: str) -> dict[str, int]:
    path = _freq_path(lang)
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        url = _FREQ_URL.format(lang)
        log.info("Downloading word frequencies %s", url)
        tmp = path.with_suffix(".part")
        try:
            urllib.request.urlretrieve(url, tmp)
        except OSError as exc:
            tmp.unlink(missing_ok=True)
            log.warning("Could not download word frequencies for %s (%s); skipping OCR spell fixes", lang, exc)
            return {}
        tmp.replace(path)
    freqs: dict[str, int] = {}
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            word, _, count = line.rstrip("\n").rpartition(" ")
            if word and count.isdigit():
                freqs[word] = int(count)
    return freqs


class Corrector:
    def __init__(self, lang: str, freqs: dict[str, int] | None = None):
        self.pairs = CONFUSIONS.get(lang.split("-")[0], [])
        self.prefixes = PREFIXES.get(lang.split("-")[0], [])
        self.final_swaps = FINAL_SWAPS.get(lang.split("-")[0], {})
        self.maqaf_readings = MAQAF_READINGS.get(lang.split("-")[0], "")
        self.maqaf_letters = MAQAF_LETTERS.get(lang.split("-")[0], "")
        self.short_words = SHORT_COMPOUND_WORDS.get(lang.split("-")[0], set())
        self.suffixes = SUFFIXES.get(lang.split("-")[0], [])
        self.freqs = freqs if freqs is not None else (load_frequencies(lang.split("-")[0]) if self.pairs else {})
        self.swap = {}
        for a, b in self.pairs:
            self.swap.setdefault(a, set()).add(b)
            self.swap.setdefault(b, set()).add(a)
        self.fixed: dict[tuple[str, str], int] = {}
        self._cache: dict[str, str] = {}

    @property
    def enabled(self) -> bool:
        return bool(self.pairs and self.freqs)

    def _known_with_prefix(self, word: str) -> bool:
        return any(
            word.startswith(p) and len(word) - len(p) >= 2 and self.freqs.get(word[len(p):], 0) >= KNOWN_MIN
            for p in self.prefixes
        )

    def _best(self, word: str) -> str:
        if word in self._cache:
            return self._cache[word]
        best = word
        own = self.freqs.get(word, 0)
        if own < KNOWN_MIN and self._known_with_prefix(word):
            own = KNOWN_MIN  # a real word with a prefix: only replace it if it is dwarfed (rule below)
        if own < KNOWN_MIN or len(word) >= 4:
            positions = [i for i, ch in enumerate(word) if ch in self.swap]
            if 0 < len(positions) <= 6:
                best_count = max(FIX_MIN - 1, own * DWARFED_RATIO if own >= KNOWN_MIN else 0)
                options = [[word[i], *sorted(self.swap[word[i]])] for i in positions]
                for combo in product(*options):
                    changes = sum(1 for i, ch in zip(positions, combo) if word[i] != ch)
                    if not changes or changes > MAX_SWAPS:
                        continue
                    chars = list(word)
                    for i, ch in zip(positions, combo):
                        chars[i] = ch
                    candidate = "".join(chars)
                    count = self.freqs.get(candidate, 0)
                    if count > best_count:
                        best, best_count = candidate, count
        if best == word and own < KNOWN_MIN and len(word) >= 3:
            best = self._final_swap(word) or word
        self._cache[word] = best
        return best

    def _final_swap(self, word: str) -> str | None:
        last = word[-1]
        if last not in self.final_swaps:
            return None
        if last == "ם" and self._known(word[:-1]):
            return None  # a word with the ending ם ("them"): התירם is התיר + ם, not התירס
        candidate = word[:-1] + self.final_swaps[last]
        return candidate if self.freqs.get(candidate, 0) >= FIX_MIN else None

    def _known(self, word: str) -> bool:
        return self.freqs.get(word, 0) >= KNOWN_MIN or self._known_with_prefix(word)

    def _compound(self, word: str) -> str | None:
        """בהירדהשער -> בהיר-השער: the maqaf read as a letter or sign, when the word is unknown but the two
        sides are common words. Of several possible splits, the one with the most common rarer side wins."""
        if self._known(word):
            return None
        inflected: bool | None = None
        best, best_score = None, FIX_MIN - 1
        for i in range(2, len(word) - 1):
            if word[i] not in self.maqaf_readings:
                continue
            left, right = word[:i], word[i + 1:]
            if len(right) < 2 or not left.isalpha() or not right.isalpha():
                continue
            if word[i] in self.maqaf_letters:
                if any(len(side) < 3 and side not in self.short_words for side in (left, right)):
                    continue
                if inflected is None:
                    inflected = any(
                        word.endswith(s) and len(word) - len(s) >= 3 and self._known(word[: -len(s)]) for s in self.suffixes
                    )
                if inflected:
                    continue
            score = min(self.freqs.get(left, 0), self.freqs.get(right, 0))
            if score > best_score:
                best, best_score = f"{left}{MAQAF}{right}", score
        return best

    def fix_marks(self, text: str) -> str:
        """Quotation marks and maqafs Tesseract misread in Hebrew text."""
        if not self.maqaf_readings:
            return text
        text = _QUOTE_RUN.sub('"', text)
        text = _STAR_JOIN.sub(MAQAF, text)
        text = _CLOSE_QUOTE.sub('"', text)
        if not self.freqs:
            return text

        def open_quote(m: re.Match[str]) -> str:
            word = m["word"]
            return f'"{word}' if self._known(word) and not self._known("י" + word) else m.group(0)

        text = _OPEN_QUOTE_YOD.sub(open_quote, text)

        def repl(m: re.Match[str]) -> str:
            token = m.group(0)
            word = token.strip(_QUOTES)
            if len(word) < 5:
                return token
            fixed = self._compound(word)
            if not fixed:
                return token
            self.fixed[(word, fixed)] = self.fixed.get((word, fixed), 0) + 1
            start = token.index(word)
            return token[:start] + fixed + token[start + len(word):]

        return _WORD.sub(repl, text)

    def fix(self, text: str) -> str:
        if not self.enabled:
            return text
        text = self.fix_marks(text)

        def repl(m: re.Match[str]) -> str:
            token = m.group(0)
            word = token.strip(_QUOTES)  # quotation marks around a word, as opposed to inside it
            if len(word) < 2 or not word.isalpha():
                return token  # numbers, pointed words, abbreviations: leave alone
            best = self._best(word)
            if best == word:
                return token
            self.fixed[(word, best)] = self.fixed.get((word, best), 0) + 1
            start = token.index(word)
            return token[:start] + best + token[start + len(word):]

        return _WORD.sub(repl, text)
