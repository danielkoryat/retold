"""What a library sync should do: a pure function from what Drive and the Kindle hold now, and what the library
remembers from the last sync, to a list of steps. No network here, so every rule can be tested directly.

Books are recognised by the MD5 of their content (Drive reports it, the Kindle computes it), so the same book with
two names is still one book, and nothing is uploaded twice.

The rules:
  * a book only on the Kindle is uploaded to Drive; a book only on Drive is copied to the Kindle
  * a book that was in Drive at the last sync and is gone now was deleted there: it is deleted everywhere
  * a book that was on the Kindle at the last sync and is gone now was deleted there: deleted everywhere too
    (the user's choice; Drive keeps it in its trash for 30 days)
  * "remove from Kindle" in the app takes it off the Kindle only; the book stays in the library
  * a book deleted in the app (a tombstone with parts still to remove) is removed from Drive and the Kindle; a
    Kindle that was asleep at the time gets it removed when it next connects, and is never mistaken for a new book
  * an exact copy of a book that is already in Drive is moved to Drive's trash
  * with the Kindle unreachable (kindle=None) nothing is decided about the Kindle

A safety brake: when more books would be deleted than a slip could explain (a wrong folder, the Kindle's storage not
mounted), the plan is blocked until the user confirms.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Remote:
    """A file in Drive (key = file id) or on the Kindle (key = file name)."""
    key: str
    name: str
    md5: str
    size: int = 0


@dataclass
class Book:
    id: str
    md5: str
    name: str
    drive_id: str | None = None
    kindle_name: str | None = None
    on_kindle: bool = True
    deleted: bool = False


@dataclass
class Step:
    kind: str  # purge | delete | upload | copy | unkindle | link | new_from_kindle | new_from_drive | trash_duplicate | forget
    book: Book | None = None
    drive: Remote | None = None
    kindle: Remote | None = None
    reason: str = ""


@dataclass
class Plan:
    steps: list[Step] = field(default_factory=list)
    external_deletes: list[Book] = field(default_factory=list)  # deleted on Drive or the Kindle, not in the app
    blocked: bool = False  # the safety brake: too many deletions to do without asking
    notes: list[str] = field(default_factory=list)

    def count(self, *kinds: str) -> int:
        return sum(1 for s in self.steps if s.kind in kinds)


def brake(deletes: int, library_size: int) -> bool:
    """More than 3 books, or more than a quarter of the library, deleted in one go."""
    return deletes > 3 or (library_size >= 2 and deletes >= 2 and deletes / library_size > 0.25)


def plan(books: list[Book], drive: list[Remote], kindle: list[Remote] | None, allow_deletes: bool = False) -> Plan:
    out = Plan()
    drive_by_id = {f.key: f for f in drive}
    drive_by_md5: dict[str, list[Remote]] = defaultdict(list)
    for f in drive:
        drive_by_md5[f.md5].append(f)
    kindle_by_name = {f.name: f for f in kindle or []}
    kindle_by_md5: dict[str, list[Remote]] = defaultdict(list)
    for f in kindle or []:
        kindle_by_md5[f.md5].append(f)
    used_drive: set[str] = set()
    used_kindle: set[str] = set()

    def first_free(candidates: list[Remote], used: set[str]) -> Remote | None:
        return next((c for c in candidates if c.key not in used), None)

    # Books deleted in the app: remove what is left of them (and claim those files, so they are not new books).
    for b in (b for b in books if b.deleted):
        d = drive_by_id.get(b.drive_id) if b.drive_id else None
        k = None
        if b.kindle_name and kindle is not None:
            k = kindle_by_name.get(b.kindle_name)
            if k is not None and k.md5 != b.md5:
                k = None
        if d is not None:
            used_drive.add(d.key)
        if k is not None:
            used_kindle.add(k.key)
        # Something left to remove or to clear; a Kindle part waits while the Kindle is unreachable.
        if b.drive_id or (b.kindle_name and kindle is not None):
            out.steps.append(Step("purge", b, d, k, "deleted in the library"))

    live = [b for b in books if not b.deleted]
    for b in live:
        d = drive_by_id.get(b.drive_id) if b.drive_id else None
        if d is None and not b.drive_id:
            d = first_free(drive_by_md5.get(b.md5, []), used_drive)
        if d is not None:
            used_drive.add(d.key)
        k = None
        if kindle is not None:
            if b.kindle_name:
                k = kindle_by_name.get(b.kindle_name)
                if k is not None and (k.md5 != b.md5 or k.key in used_kindle):
                    k = None
            else:
                k = first_free(kindle_by_md5.get(b.md5, []), used_kindle)
            if k is not None:
                used_kindle.add(k.key)

        gone_from_drive = bool(b.drive_id) and d is None
        gone_from_kindle = kindle is not None and bool(b.kindle_name) and k is None and b.on_kindle
        if gone_from_drive or gone_from_kindle:
            reason = "deleted in Google Drive" if gone_from_drive else "deleted on the Kindle"
            out.steps.append(Step("delete", b, d, k, reason))
            out.external_deletes.append(b)
            continue
        if d is None:
            if k is not None:
                out.steps.append(Step("upload", b, None, k, "not in Google Drive yet"))
            elif kindle is not None:
                out.steps.append(Step("forget", b, None, None, "no copy left anywhere"))
            continue
        if kindle is None:
            if d.key != b.drive_id:
                out.steps.append(Step("link", b, d, None))
            continue
        if b.on_kindle and k is None:
            out.steps.append(Step("copy", b, d, None, "not on the Kindle yet"))
        elif not b.on_kindle and k is not None:
            out.steps.append(Step("unkindle", b, d, k, "removed from the Kindle in the library"))
        elif d.key != b.drive_id or (k.key if k else None) != b.kindle_name:
            out.steps.append(Step("link", b, d, k))

    known_md5 = {b.md5 for b in live}
    seen_new_md5: set[str] = set()
    for f in drive:
        if f.key in used_drive:
            continue
        if f.md5 in known_md5 or f.md5 in seen_new_md5:
            out.steps.append(Step("trash_duplicate", None, f, None, "an exact copy of a book already in the library"))
            continue
        seen_new_md5.add(f.md5)
        k = first_free(kindle_by_md5.get(f.md5, []), used_kindle) if kindle is not None else None
        if k is not None:
            used_kindle.add(k.key)
        out.steps.append(Step("new_from_drive", None, f, k, "new in Google Drive"))
    for f in kindle or []:
        if f.key in used_kindle:
            continue
        if f.md5 in known_md5 or f.md5 in seen_new_md5:
            out.notes.append(f"{f.name} is a second copy of a book already in the library; left on the Kindle")
            continue
        seen_new_md5.add(f.md5)
        out.steps.append(Step("new_from_kindle", None, None, f, "new on the Kindle"))

    if out.external_deletes and not allow_deletes and brake(len(out.external_deletes), len(live)):
        out.blocked = True
    if kindle is not None and not kindle and not allow_deletes and any(b.kindle_name and b.on_kindle for b in live):
        out.blocked = True
        out.notes.append("The Kindle's books folder is empty")
    return out
