"""Translate a book into Hebrew, correct the OCR errors of a Hebrew book, or rewrite an old-fashioned Hebrew book in
modern Hebrew, with AI models (local app only).

The EPUB keeps its structure: every paragraph, heading and list item is sent as plain text, in groups, separated by
blank lines; inline markup (italics, links, anchors) travels as numbered markers such as ⟨1⟩ that must come back
in place. Every answer is checked paragraph by paragraph before it is used:

  translation   it must be Hebrew, of a plausible length, keep most of the source's sentences, and keep the
                markers; a paragraph that fails is retried on its own, and the result is noted in the report;
  OCR fixing    a correction must stay very close to the original (same length within a few percent, nearly the
                same letters): anything that looks like rewriting is rejected and the original kept;
  modernizing   the rewrite must be Hebrew, of a similar length, keep the sentences, every number (footnote marks,
                years), the foreign words and the markers; a paragraph that still fails is kept as it was.

Each finished paragraph is cached in the job's folder, so a job stopped by a restart, a quota or an error continues
where it was. Providers are tried in the order chosen (ai.ProviderChain). Tasks without running context (OCR fixing,
modernizing) send several groups at once when the provider allows it.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import logging
import re
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from lxml import etree

from .ai import ProviderChain
from .enrich import EnrichOptions, EpubPackage, enrich_epub

log = logging.getLogger(__name__)

XHTML = "{http://www.w3.org/1999/xhtml}"
BLOCKS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "dd", "dt", "figcaption", "td", "th", "div"}
HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
HEB = re.compile(r"[֐-׿]")
LATIN_WORD = re.compile(r"[A-Za-z]{2,}")
SENT_END = re.compile(r"[.!?…]+[\"'”’)\]]*(?=\s|$)")
MARK = re.compile(r"⟨(\d+)⟩")
QUOTES = re.compile(r'["“”„«»]')
GROUP_CHARS = {"translate": 2000, "ocrfix": 2600, "modernize": 2300}
NUMBER = re.compile(r"\d+")
SUPERSCRIPT = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")  # models like to write footnote marks as ¹ ²
NOTE_LABEL = re.compile(r"^((?:⟨\d+⟩)*\d{1,3}\)(?:⟨\d+⟩)*)\s")  # "3) " at the start of a note


def _tidy_rewrite(src: str, out: str) -> str:
    """A modern rewrite with its footnote marks as plain digits and the note's number label ("3) ") put back
    when the model dropped it."""
    out = out.translate(SUPERSCRIPT).strip()
    label = NOTE_LABEL.match(src)
    if label and not out.startswith(label.group(1)):
        bare = re.sub(r"⟨\d+⟩", "", label.group(1))
        if out.startswith(bare):
            out = out[len(bare):].lstrip()
        out = f"{label.group(1)} {out}"
    return out
PIECE_CHARS = 1800

Progress = Callable[[int, int], None]


# ------------------------------------------------------------------------------------------- the book's text


@dataclass
class Unit:
    """One block of the book (a paragraph, heading...), split into pieces when it is very long."""
    doc: str
    element: object
    tags: list[str]
    pieces: list[str]           # tokenized text of each piece
    heading: bool = False
    results: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(self.pieces)


def _local(tag) -> str:
    return tag.replace(XHTML, "").lower() if isinstance(tag, str) else ""


def inner_xml(el) -> str:
    parts = [el.text or ""]
    for child in el:
        parts.append(re.sub(r'\s+xmlns(:\w+)?="[^"]*"', "", etree.tostring(child, encoding="unicode", with_tail=True)))
    return "".join(parts)


def tokenize(xml: str) -> tuple[str, list[str]]:
    tags: list[str] = []

    def sub(m):
        tags.append(m.group(0))
        return f"⟨{len(tags)}⟩"
    return re.sub(r"<[^>]+>", sub, xml), tags


def detokenize(text: str, tags: list[str]) -> str | None:
    if [int(n) for n in MARK.findall(text)] != list(range(1, len(tags) + 1)):
        return None
    return MARK.sub(lambda m: tags[int(m.group(1)) - 1], text)


def unescape(text: str) -> str:
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def split_long(text: str, limit: int = PIECE_CHARS) -> list[str]:
    """A very long paragraph in sentence groups no longer than limit (markers never split)."""
    if len(text) <= limit:
        return [text]
    sentences = re.split(r"(?<=[.!?…])\s+", text)
    pieces, cur = [], ""
    for s in sentences:
        if cur and len(cur) + len(s) + 1 > limit:
            pieces.append(cur)
            cur = s
        else:
            cur = f"{cur} {s}".strip()
    if cur:
        pieces.append(cur)
    return pieces


def read_units(pkg: EpubPackage) -> tuple[list[Unit], dict[str, object]]:
    """Every text block of the book's content documents, in reading order, and the parsed documents."""
    nav = pkg.nav_item()
    skip = {pkg.item_path(nav)} if nav is not None else set()
    units, roots = [], {}
    for path in pkg.content_docs():
        if path in skip or path not in pkg.files:
            continue
        root = pkg.parse_xhtml(path)
        if root is None:
            continue
        body = root.find(f".//{XHTML}body")
        if body is None:
            continue
        roots[path] = root
        for el in body.iter():
            tag = _local(el.tag)
            if tag not in BLOCKS:
                continue
            if any(_local(d.tag) in BLOCKS or _local(d.tag) == "pre" for d in el.iterdescendants()):
                continue
            if el.getparent() is not None and _local(el.getparent().tag) == "pre":
                continue
            xml = inner_xml(el).strip()
            text, tags = tokenize(xml)
            plain = unescape(MARK.sub("", text))
            if sum(ch.isalpha() for ch in plain) < 2:
                continue
            text = " ".join(unescape(text).split())
            units.append(Unit(path, el, tags, split_long(text), heading=tag in HEADINGS))
    return units, roots


# ------------------------------------------------------------------------------------------- prompts


TRANSLATE_SYSTEM = """You are an award-winning literary translator from English into Hebrew, translating books for a major Israeli publisher.

Translate into natural, fluent, modern literary Hebrew, as a professional human translator would:
- Convey the full meaning, tone, voice, rhythm and register; keep the author's style and sentence structure, and keep every full stop where the original has one.
- Render idioms, metaphors and humour with natural Hebrew equivalents; never word for word when that sounds foreign.
- Correct Hebrew grammar, especially gender and number agreement; keep names and terms consistent.
- Translate everything: never omit, summarise, soften, explain or add. Do not add quotation marks or "he said" that the original does not have.
{notes}
FORMAT: the text has {n} paragraph(s) separated by blank lines. Return exactly {n} translated paragraph(s), in the same order, separated by blank lines, and nothing else. Markers such as ⟨1⟩ ⟨2⟩ stand for formatting: keep each one exactly once, in the matching place."""

OCRFIX_SYSTEM = """You are a meticulous Hebrew proofreader correcting the OCR errors of a scanned Hebrew book.

Correct ONLY errors of the scanning process:
- misread letters (ד/ר, ה/ח/ת, ו/ז/ן/י, ב/כ, ם/ס, ט/מ, ע/צ, final and non-final forms), misread digits and punctuation;
- words wrongly split in two or joined together, broken hyphenation, stray characters, a missing or doubled letter.
Do NOT rephrase, modernise, change spelling conventions (כתיב מלא/חסר), grammar, punctuation style or word order, and do not add or remove words. When unsure, leave the text exactly as it is.
{notes}
FORMAT: the text has {n} paragraph(s) separated by blank lines. Return exactly {n} paragraph(s), in the same order, separated by blank lines, and nothing else. Markers such as ⟨1⟩ ⟨2⟩ stand for formatting: keep each one exactly once, in the same place."""


MODERNIZE_SYSTEM = """You are an expert Hebrew editor. You are given paragraphs from a Hebrew book (often an older translation) whose language is old-fashioned literary Hebrew: archaic vocabulary and grammar (e.g. "בהבליגו", "נתחייך", "שרוצה הוא", "הריהן", "איפוא"), inverted word order, long winding sentences.

Rewrite each paragraph in clear, natural, contemporary Israeli Hebrew, the way a good modern publisher would edit a classic for today's readers:
- Keep the full meaning: every idea, event, example, name and line of dialogue. Do not summarize, shorten, explain, comment or add anything.
- Replace archaic words and constructions with everyday modern ones, and use natural modern word order. You may split a very long sentence, but keep the author's voice, tone and argument.
- The text may come from a scan and contain OCR errors: short words (על, של, לא, כי, גם, כל, מי, זה, פי) moved to the wrong place in the sentence, words broken by a hyphen and space, misread letters, stray symbols. Repair them so every sentence reads correctly.
- Keep every footnote number that follows a word or punctuation mark (e.g. "במשיכת גיר;1", "עליונה1") right after the same word, and keep the number label at the start of a note (e.g. "3) ") exactly as it is. Only digits that are plainly part of a scanning error inside a word or year may be repaired.
- Keep quotations in foreign languages exactly as they are.
- Write without niqqud, in standard modern spelling (כתיב מלא).
{notes}
FORMAT: the text has {n} paragraph(s) separated by blank lines. Return exactly {n} rewritten paragraph(s), in the same order, separated by blank lines, and nothing else (no title, notes or explanations). Markers such as ⟨1⟩ ⟨2⟩ stand for formatting: keep each one exactly once, in the matching place."""

SYSTEMS = {"translate": TRANSLATE_SYSTEM, "ocrfix": OCRFIX_SYSTEM, "modernize": MODERNIZE_SYSTEM}


def _system(task: str, n: int, notes: str) -> str:
    block = f"\nNOTES ABOUT THIS BOOK:\n{notes.strip()}\n" if notes and notes.strip() else ""
    return SYSTEMS[task].format(n=n, notes=block)


def _parse(reply: str, n: int) -> list[str] | None:
    reply = re.sub(r"</?TRANSLATION>|```[a-z]*", "", reply).strip()
    parts = [p.strip() for p in re.split(r"\n\s*\n", reply) if p.strip()]
    if len(parts) != n and n == 1:
        return [" ".join(parts)] if parts else None
    return parts if len(parts) == n else None


# ------------------------------------------------------------------------------------------- checks


def translation_problem(src: str, out: str) -> str | None:
    s, o = MARK.sub("", src), MARK.sub("", out)
    heb, lat = len(HEB.findall(o)), sum(len(w) for w in LATIN_WORD.findall(o))
    if not o.strip():
        return "empty"
    if sum(ch.isalpha() for ch in s) >= 12 and heb < 0.5 * (heb + lat):
        return "not in Hebrew"
    if len(s) >= 60:
        ratio = len(o) / len(s)
        if ratio < 0.35:
            return f"too short ({ratio:.2f})"
        if ratio > 1.7:
            return f"too long ({ratio:.2f})"
    ss, os_ = len(SENT_END.findall(s)), len(SENT_END.findall(o))
    if ss >= 4 and os_ < 0.5 * ss:
        return f"{os_} sentences for {ss}"
    if [int(n) for n in MARK.findall(out)] != [int(n) for n in MARK.findall(src)]:
        return "formatting markers"
    return None


def modernize_problem(src: str, out: str) -> str | None:
    """Whether a modern rewrite of a Hebrew paragraph kept everything: language, length, sentences, numbers
    (footnote marks, years), foreign words and formatting markers."""
    s, o = MARK.sub("", src), MARK.sub("", out)
    if not o.strip():
        return "empty"
    hs, ho = len(HEB.findall(s)), len(HEB.findall(o))
    if hs >= 12 and ho < 0.5 * (ho + sum(len(w) for w in LATIN_WORD.findall(o))):
        return "not in Hebrew"
    if len(s) >= 60:
        ratio = len(o) / len(s)
        if ratio < 0.6:
            return f"too short ({ratio:.2f})"
        if ratio > 1.5:
            return f"too long ({ratio:.2f})"
    ss, os_ = len(SENT_END.findall(s)), len(SENT_END.findall(o))
    if ss >= 4 and os_ < 0.6 * ss:
        return f"{os_} sentences for {ss}"
    found = set(NUMBER.findall(o))
    missing = sorted(set(NUMBER.findall(s)) - found, key=len)
    if missing:
        return f"number {missing[0]} missing"
    if len(LATIN_WORD.findall(o)) < 0.8 * len(LATIN_WORD.findall(s)):
        return "foreign words missing"
    if [int(n) for n in MARK.findall(out)] != [int(n) for n in MARK.findall(src)]:
        return "formatting markers"
    return None


CHECKS = {"translate": translation_problem, "modernize": modernize_problem}

NIQQUD = re.compile(r"[֑-ׇ]")


def correction_problem(src: str, out: str) -> str | None:
    """Whether an answer can be used at all (the individual word changes are judged by merge_corrections)."""
    if not out.strip():
        return "empty"
    if [int(n) for n in MARK.findall(out)] != [int(n) for n in MARK.findall(src)]:
        return "formatting markers"
    if abs(len(out) - len(src)) > max(12, 0.3 * len(src)):
        return "length changed"
    return None


def _letters(text: str) -> str:
    return "".join(ch for ch in text if ch.isalnum())


# Letters a scanner confuses in Hebrew print, including final and non-final forms.
CONFUSABLE = ["דרך", "החת", "וזןי", "בכ", "םס", "טמם", "עצ", "גנ", "כך", "מם", "נן", "פף", "צץ"]


def _confusable(x: str, y: str) -> bool:
    return any(x in group and y in group for group in CONFUSABLE)


def _edit_ok(before: list[str], after: list[str]) -> bool:
    """A word-level change an OCR correction may make, and nothing else:
    a word wrongly split or joined, a stray character or punctuation glitch, a letter misread as one it resembles,
    or one missing/doubled letter. Never vowel marks, spelling style (adding or dropping י/ו), word endings,
    a different word, new Latin text or changed formatting markers."""
    a, b = " ".join(before), " ".join(after)
    if not before or not after:  # a deleted or inserted word: only stray non-letters may go
        return not after and not _letters(a) and len(a) <= 3
    if abs(len(before) - len(after)) > 1 or MARK.findall(a) != MARK.findall(b):
        return False
    if NIQQUD.findall(a) != NIQQUD.findall(b) or len(LATIN_WORD.findall(b)) > len(LATIN_WORD.findall(a)):
        return False
    la, lb = _letters(a), _letters(b)
    if la == lb:
        return True  # only spaces or punctuation changed: a split/joined word, a stray character
    strip = lambda t: t.replace("י", "").replace("ו", "")  # noqa: E731
    if strip(la) == strip(lb):
        return False  # spelling style (כתיב מלא/חסר), not a scanning error
    if len(la) == len(lb):
        diffs = [(x, y) for x, y in zip(la, lb) if x != y]
        return len(diffs) <= 2 and all(_confusable(x, y) for x, y in diffs)
    if abs(len(la) - len(lb)) == 1 and min(len(la), len(lb)) >= 3:
        longer, shorter = (la, lb) if len(la) > len(lb) else (lb, la)
        for k in range(len(longer)):
            if longer[:k] + longer[k + 1:] == shorter:
                return k < len(longer) - 1  # a letter missing or doubled inside the word, not a new ending
    return False


def merge_corrections(src: str, out: str) -> tuple[str, list[dict], int]:
    """The source with only the acceptable word changes of out applied; the accepted changes; how many rejected."""
    a, b = src.split(" "), out.split(" ")
    result, accepted, rejected = [], [], 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            result += a[i1:i2]
        elif _edit_ok(a[i1:i2], b[j1:j2]):
            result += b[j1:j2]
            accepted.append({"before": " ".join(a[i1:i2]), "after": " ".join(b[j1:j2])})
        else:
            result += a[i1:i2]
            rejected += 1
    return " ".join(result), accepted, rejected


def strip_added_quotes(source: str, text: str) -> str:
    """Quotation marks a translation added to a paragraph whose source has none; gershayim (מו"ל) are kept."""
    if QUOTES.search(source):
        return text
    text = re.sub(r':\s*["“”„](?=\S)', ", ", text)
    return re.sub(r'(?<![א-תA-Za-z0-9])["“”„]|["“”„](?![א-תA-Za-z0-9])', "", text)


# ------------------------------------------------------------------------------------------- the engine


class Cache:
    def __init__(self, path: Path):
        self.path = path
        try:
            self.data: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}

    @staticmethod
    def key(task: str, text: str) -> str:
        return hashlib.sha1(f"{task}\x00{text}".encode()).hexdigest()

    def get(self, task: str, text: str) -> str | None:
        return self.data.get(self.key(task, text))

    def put(self, task: str, text: str, result: str) -> None:
        self.data[self.key(task, text)] = result

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class Report:
    task: str
    paragraphs: int = 0
    pieces: int = 0
    changed: int = 0
    kept: int = 0
    flagged: list[dict] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)
    providers: dict = field(default_factory=dict)
    formatting_dropped: int = 0
    rejected_edits: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


def run(task: str, data: bytes, chain: ProviderChain, cache_path: Path, notes: str = "", title: str = "",
        authors: list[str] | None = None, progress: Progress | None = None) -> tuple[bytes, Report]:
    """Translate (task "translate"), correct (task "ocrfix") or modernize (task "modernize") a book; returns the
    new EPUB and a report."""
    t0 = time.time()
    pkg = EpubPackage(data)
    units, roots = read_units(pkg)
    cache = Cache(cache_path)
    report = Report(task, paragraphs=len(units))
    pieces = [(u, i) for u in units for i in range(len(u.pieces))]
    report.pieces = len(pieces)
    total = len(pieces)
    results: dict[tuple[int, int], str] = {}
    pending = []
    for u, i in pieces:
        hit = cache.get(task, u.pieces[i])
        if hit is not None:
            results[(id(u), i)] = hit
        else:
            pending.append((u, i))
    done = total - len(pending)
    if progress:
        progress(done, total)
    if done:
        log.info("Continuing: %d of %d paragraphs already done", done, total)
    groups, k = [], 0
    while k < len(pending):
        group, size = [], 0
        while k < len(pending) and (not group or size + len(pending[k][0].pieces[pending[k][1]]) <= GROUP_CHARS[task]):
            u, i = pending[k]
            group.append((u, i))
            size += len(u.pieces[i])
            k += 1
        groups.append(group)
    started, done_at_start = time.time(), done

    def finish(group: list, outs: list[str]) -> None:
        nonlocal done
        for (u, i), out in zip(group, outs):
            results[(id(u), i)] = out
            cache.put(task, u.pieces[i], out)
        cache.save()
        done += len(group)
        if progress:
            progress(done, total)
        rate = (done - done_at_start) / max(1.0, time.time() - started)
        if rate:
            log.info("%d/%d paragraphs (%d%%), about %d min left", done, total, 100 * done // total,
                     round((total - done) / rate / 60))

    workers = 1 if task == "translate" else min(chain.parallel, max(1, len(groups)))
    if workers == 1:
        previous = ""
        for group in groups:
            outs = _request(task, chain, [u.pieces[i] for u, i in group], notes, previous)
            finish(group, outs)
            if task == "translate" and outs:
                previous = MARK.sub("", outs[-1])[-300:]
    else:
        log.info("Sending %d requests at a time", workers)
        _run_parallel(task, chain, groups, notes, workers, finish)
    # Write the results back into the book.
    for u in units:
        parts = [results[(id(u), i)] for i in range(len(u.pieces))]
        if task == "translate":
            _apply_translation(u, parts, report)
        elif task == "modernize":
            _apply_modernized(u, parts, report)
        else:
            _apply_correction(u, parts, report)
    for path, root in roots.items():
        if task == "translate":
            html = root if _local(root.tag) == "html" else root.getroottree().getroot()
            html.set("lang", "he")
            html.set("{http://www.w3.org/XML/1998/namespace}lang", "he")
            html.set("dir", "rtl")
        # Serialize the whole tree so the DOCTYPE stays.
        pkg.set_text(path, '<?xml version="1.0" encoding="utf-8"?>\n' + etree.tostring(root.getroottree(), encoding="unicode"))
    language = "he"
    if task == "translate":
        _hebrew_contents(pkg, units)
        if not title:
            src_title = (pkg.dc("title")[0].text or "").strip() if pkg.dc("title") else ""
            if src_title:
                try:
                    reply, _ = chain.chat(_system("translate", 1, notes), src_title, max_tokens=200)
                    title = (_parse(reply, 1) or [""])[0]
                except Exception:  # noqa: BLE001 -- the title is not worth failing the book for
                    title = ""
    out, _changes = enrich_epub(pkg.save(), EnrichOptions(language=language, title=title or None,
                                                          authors=authors or None, ocr_fixes=False))
    report.providers = chain.usage()
    report.seconds = round(time.time() - t0, 1)
    return out, report


def _run_parallel(task: str, chain: ProviderChain, groups: list, notes: str, workers: int, finish) -> None:
    """The groups, `workers` requests at a time; results are handed to finish (and cached) as they arrive. When a
    request fails for good (every provider out of quota), no new ones start; those in flight are finished and kept,
    then the error is raised."""
    error: BaseException | None = None
    queue = iter(groups)
    with ThreadPoolExecutor(workers, thread_name_prefix=f"ai-{task}") as pool:
        inflight: dict = {}

        def submit() -> None:
            group = next(queue, None)
            if group is not None:
                inflight[pool.submit(_request, task, chain, [u.pieces[i] for u, i in group], notes, "")] = group

        for _ in range(workers):
            submit()
        while inflight:
            finished, _ = wait(inflight, return_when=FIRST_COMPLETED)
            for future in finished:
                group = inflight.pop(future)
                try:
                    outs = future.result()
                except Exception as exc:  # noqa: BLE001 -- raised after the requests in flight are saved
                    error = error or exc
                    continue
                finish(group, outs)
                if error is None:
                    submit()
    if error is not None:
        raise error


def _request(task: str, chain: ProviderChain, sources: list[str], notes: str, previous: str) -> list[str]:
    """Results for a group of paragraphs; a paragraph whose result fails its check is retried on its own."""
    check = CHECKS.get(task, correction_problem)
    outs: list[str | None] = [None] * len(sources)
    user = "\n\n".join(sources)
    if task == "translate" and previous:
        user = f"(For context only, the end of the previous passage, already translated: «{previous}»)\n\n{user}"
    try:
        reply, _ = chain.chat(_system(task, len(sources), notes), user, max_tokens=_budget(task, sources))
        parsed = _parse(reply, len(sources))
    except Exception:
        raise
    if parsed is None and task == "translate" and previous:
        reply, _ = chain.chat(_system(task, len(sources), notes), "\n\n".join(sources), max_tokens=_budget(task, sources))
        parsed = _parse(reply, len(sources))
    if parsed is not None and task == "modernize":
        parsed = [_tidy_rewrite(src, out) for src, out in zip(sources, parsed)]
    if parsed is not None:
        for j, (src, out) in enumerate(zip(sources, parsed)):
            if check(src, out) is None:
                outs[j] = out
    for j, src in enumerate(sources):
        if outs[j] is not None:
            continue
        first = parsed[j] if parsed is not None else None
        reply, _ = chain.chat(_system(task, 1, notes), src, max_tokens=_budget(task, [src]))
        second = (_parse(reply, 1) or [""])[0]
        if task == "modernize" and second:
            second = _tidy_rewrite(src, second)
        if check(src, second) is None:
            outs[j] = second
        elif task == "ocrfix":
            outs[j] = src  # unusable answers: keep the original
        elif task == "modernize":
            # A rewrite that only lost its formatting markers (used as plain text) or a number (often a footnote
            # mark garbled by the scan) is still used, and the paragraph is listed to check; anything else that
            # fails (missing sentences, wrong length, empty) keeps the original paragraph, also listed.
            def minor(c: str) -> bool:
                problem = modernize_problem(src, c)
                return problem == "formatting markers" or problem.startswith("number ")
            usable = [c for c in (second, first) if c and minor(c)]
            outs[j] = usable[0] if usable else src
        else:
            candidates = [c for c in (second, first) if c]
            outs[j] = min(candidates, key=lambda c: _badness(src, c)) if candidates else ""
    return [o or "" for o in outs]


def _budget(task: str, sources: list[str]) -> int:
    chars = sum(len(s) for s in sources)
    return int(chars * {"translate": 1.6, "modernize": 1.5}.get(task, 1.3)) + 300


def _badness(src: str, out: str) -> int:
    problem = translation_problem(src, out)
    return 0 if problem is None else 1 if "markers" in problem else 2


# The wrapper a paragraph's new content is parsed in: the book's markup may use the epub: prefix (noteref links).
WRAP = '<x xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">{}</x>'


def _plain_with_anchors(unit: Unit, text: str) -> str:
    """The text without its formatting, with the paragraph's link targets put back at the start, so links to them
    still work. A target with content (a noteref such as <a id=... href=...>*</a>) is kept whole."""
    anchors = []
    tags = unit.tags
    for k, t in enumerate(tags):
        if re.match(r"<a\b[^>]*\bid=", t):
            if t.endswith("/>"):
                anchors.append(t)
            elif k + 1 < len(tags) and tags[k + 1] == "</a>":
                inner = re.search(rf"⟨{k + 1}⟩(.*?)⟨{k + 2}⟩", unit.text)
                anchors.append(t + (inner.group(1) if inner else "") + "</a>")
    return "".join(anchors) + escape(MARK.sub("", text))


def _set_content(unit: Unit, text: str, report: Report) -> bool:
    xml = detokenize(text, unit.tags)
    frag = None
    if xml is not None:
        xml = MARK.sub("", xml)
        xml = re.sub(r"&(?![a-zA-Z]+;|#\d+;|#x[0-9a-fA-F]+;)", "&amp;", xml)
        try:
            frag = etree.fromstring(WRAP.format(xml))
        except etree.XMLSyntaxError:
            frag = None
    if frag is None:
        # The formatting could not be kept: plain text, with the anchors (link targets) put back.
        report.formatting_dropped += 1
        for candidate in (_plain_with_anchors(unit, text), escape(MARK.sub("", text))):
            try:
                frag = etree.fromstring(WRAP.format(candidate))
                break
            except etree.XMLSyntaxError:
                continue
        else:
            return False
    el = unit.element
    for child in list(el):
        el.remove(child)
    el.text = frag.text
    for child in frag:
        el.append(child)
    return True


def _apply_translation(unit: Unit, parts: list[str], report: Report) -> None:
    text = " ".join(p.strip() for p in parts if p.strip())
    source = unit.text
    text = strip_added_quotes(MARK.sub("", source), text)
    problem = translation_problem(source, text)
    if problem:
        report.flagged.append({"doc": unit.doc, "problem": problem, "source": MARK.sub("", source)[:200],
                               "translation": MARK.sub("", text)[:200]})
    if text and _set_content(unit, text, report):
        report.changed += 1
    else:
        report.kept += 1


def _apply_modernized(unit: Unit, parts: list[str], report: Report) -> None:
    text = " ".join(p.strip() for p in parts if p.strip())
    source = unit.text
    if not text or text == source:
        report.kept += 1
        plain = MARK.sub("", source)
        if len(plain) >= 150 and HEB.search(plain):  # a long paragraph no model could rewrite within the checks
            report.flagged.append({"doc": unit.doc, "problem": "kept unchanged (no rewrite passed the checks)",
                                   "source": plain[:200], "translation": ""})
        return
    problem = modernize_problem(source, text)
    if problem and problem != "formatting markers":
        report.flagged.append({"doc": unit.doc, "problem": problem, "source": MARK.sub("", source)[:200],
                               "translation": MARK.sub("", text)[:200]})
    if _set_content(unit, text, report):
        report.changed += 1
        if len(report.samples) < 40:
            report.samples.append({"before": MARK.sub("", source)[:300], "after": MARK.sub("", text)[:300]})
    else:
        report.kept += 1


def _apply_correction(unit: Unit, parts: list[str], report: Report) -> None:
    source = unit.text
    merged, accepted = [], []
    for piece, out in zip(unit.pieces, parts):
        out = " ".join(out.split())
        if not out or correction_problem(piece, out):
            merged.append(piece)
            continue
        text, ok, rejected = merge_corrections(piece, out)
        merged.append(text)
        accepted += ok
        report.rejected_edits += rejected
    text = " ".join(merged)
    if text == source or not accepted:
        report.kept += 1
        return
    if _set_content(unit, text, report):
        report.changed += 1
        report.samples.extend(accepted[:max(0, 300 - len(report.samples))])
    else:
        report.kept += 1


def _hebrew_contents(pkg: EpubPackage, units: list[Unit]) -> None:
    """Contents entries still in English: the translation of the matching heading, or the chapter's first words."""
    translated = {}
    for u in units:
        src = " ".join(MARK.sub("", u.text).split())
        out = " ".join(MARK.sub("", "".join(u.element.itertext())).split())
        if src and HEB.search(out):
            translated.setdefault(src.lower(), out)
    firsts: dict[str, str] = {}
    for u in units:
        if u.doc not in firsts:
            words = [w for w in "".join(u.element.itertext()).split() if HEB.search(w)][:6]
            if words:
                firsts[u.doc] = " ".join(words) + " …"

    def relabel(label: str, target: str, base: str) -> str:
        if HEB.search(label) or not label.strip():
            return label
        key = " ".join(unescape(label).split()).lower()
        if key in translated:
            return escape(translated[key])
        path = pkg.resolve(base, target.split("#")[0]) if target else ""
        return escape(firsts.get(path, label))

    import posixpath
    for path in list(pkg.files):
        low = path.lower()
        if not low.endswith((".ncx", ".xhtml", ".html", ".htm", ".xml")):
            continue
        text = pkg.files[path].decode("utf-8", "replace")
        base = posixpath.dirname(path)
        if low.endswith(".ncx"):
            new = re.sub(r'(<navLabel>\s*<text>)([^<]*)(</text>\s*</navLabel>\s*<content\s+src=")([^"]+)',
                         lambda m: m.group(1) + relabel(m.group(2), m.group(4), base) + m.group(3) + m.group(4), text)
        elif 'epub:type="toc"' in text or "<nav" in text:
            new = re.sub(r'(<a\s[^>]*href="([^"]+)"[^>]*>)([^<]+)(</a>)',
                         lambda m: m.group(1) + relabel(m.group(3), m.group(2), base) + m.group(4), text)
        else:
            continue
        if new != text:
            pkg.set_text(path, new)
