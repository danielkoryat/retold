"""The book library (local app): every EPUB in the Google Drive folder "Kindle Books", kept in step with the
KOReader books folder on the Kindle.

The library remembers each book (title, author, cover thumbnail, where it is) in the `books` table; Drive is the
master copy. A sync (shelfplan.py decides, this module carries it out) runs:
  * when you click "Sync now", delete a book, add one, or take one off the Kindle;
  * by itself while the app runs: as soon as the Kindle wakes up and answers, every 15 minutes while it stays
    awake, and every 15 minutes for Drive alone while it sleeps;
  * when the Kindle wakes itself up from sleep to sync (the KOReader plugin in kindle_plugin/ does that every few
    hours and goes back to sleep once the sync is done).

Settings live in data/library.json (the Kindle's address, key and folder; the Drive folder's name; how often the
Kindle wakes up). Deleted books' KOReader reading data (.sdr metadata) is kept in data/library/removed/.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import re
import shutil
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

from .db import Database
from .drive import Drive, DriveError, DriveNotConnected
from .kindle import Kindle, KindleConfig, KindleError, KindleUnreachable, reachable
from .shelfplan import Book, Plan, Remote, Step, plan
from .uploads import UploadRejected, check_epub

log = logging.getLogger(__name__)

PLUGIN_SOURCE = Path(__file__).parent / "kindle_plugin"
PLUGIN_VERSION = "1"
AWAKE_SYNC_SECONDS = 15 * 60  # while the Kindle stays awake, sync again this often
DRIVE_SYNC_SECONDS = 15 * 60  # while it sleeps, look at Drive this often
PROBE_SECONDS = 30  # how often the app checks whether the Kindle answers (it stays awake 3 minutes when it wakes to sync)
MAX_BOOK_MB = 300


# -- settings ------------------------------------------------------------------------------------------------

@dataclass
class ShelfConfig:
    kindle: KindleConfig = field(default_factory=KindleConfig)
    drive_folder: str = "Kindle Books"
    auto: bool = True  # sync by itself while the app runs
    wake_hours: float = 3.0  # the Kindle wakes up from sleep to sync this often (0: never)

    @classmethod
    def load(cls, data_dir: Path) -> "ShelfConfig":
        default_key = Path.home() / ".ssh" / "kindle_koreader"
        path = data_dir / "library.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        k = raw.get("kindle", {})
        kindle = KindleConfig(
            host=str(k.get("host", "")).strip(), port=int(k.get("port", 2222)), user=str(k.get("user", "root")),
            key=str(k.get("key") or (default_key if default_key.is_file() else "")),
            folder=str(k.get("folder", "/mnt/us/documents/KOreaderbooks")).rstrip("/") or "/mnt/us/documents/KOreaderbooks",
        )
        return cls(kindle=kindle, drive_folder=str(raw.get("drive_folder") or "Kindle Books").strip(),
                   auto=bool(raw.get("auto", True)), wake_hours=float(raw.get("wake_hours", 3.0)))

    def save(self, data_dir: Path) -> None:
        path = data_dir / "library.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**asdict(self), "kindle": asdict(self.kindle)}, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)


# -- what a book is ------------------------------------------------------------------------------------------

def md5_of(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 -- matching Drive's and md5sum's checksums, not security
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def title_from_name(name: str) -> tuple[str, str]:
    """("Title", "Author") from a file name such as "Title - Author.epub"."""
    stem = re.sub(r"\.epub$", "", name, flags=re.I).replace("_", " ").strip()
    title, sep, author = stem.rpartition(" - ")
    return (title.strip(), author.strip()) if sep and title.strip() else (stem, "")


def book_facts(path: Path, name: str) -> dict[str, Any]:
    """Title, authors, language and a cover thumbnail (JPEG bytes or None) from an EPUB; the file name when the
    book says nothing."""
    from ..enrich import NS, EpubPackage

    title, authors = title_from_name(name)
    facts: dict[str, Any] = {"title": title, "authors": authors, "language": "", "cover": None}
    try:
        pkg = EpubPackage.open(path)
        meta = pkg.metadata
        if meta is not None:
            found = " ".join((meta.findtext("dc:title", default="", namespaces=NS) or "").split())
            creators = [" ".join((c.text or "").split()) for c in meta.findall("dc:creator", NS)]
            language = (meta.findtext("dc:language", default="", namespaces=NS) or "").strip()
            facts["title"] = found or facts["title"]
            facts["authors"] = ", ".join(c for c in creators if c) or facts["authors"]
            facts["language"] = language[:20]
        item = pkg.cover_item()
        data = pkg.files.get(pkg.item_path(item)) if item is not None else None
        if data:
            facts["cover"] = thumbnail(data)
    except Exception as exc:  # noqa: BLE001 -- a damaged book still belongs in the library
        log.info("Could not read %s: %s", name, exc)
    return facts


def thumbnail(image: bytes) -> bytes | None:
    from PIL import Image

    try:
        with Image.open(io.BytesIO(image)) as img:
            img = img.convert("RGB")
            img.thumbnail((360, 540))
            out = io.BytesIO()
            img.save(out, "JPEG", quality=85, optimize=True)
            return out.getvalue()
    except Exception:  # noqa: BLE001 -- not a picture we can read
        return None


def kindle_name_for(name: str) -> str:
    """A file name the Kindle accepts: no slashes or control characters, at most 240 bytes, ending in .epub."""
    clean = re.sub(r'[\x00-\x1f/\\]+', " ", name).strip().strip(".") or "book"
    stem = re.sub(r"\.epub$", "", clean, flags=re.I).strip() or "book"
    while len((stem + ".epub").encode("utf-8")) > 240:
        stem = stem[:-1]
    return stem.rstrip() + ".epub"


def name_for(title: str, authors: str) -> str:
    base = f"{title} - {authors}" if authors else title
    base = re.sub(r'[<>:"|?*/\\]+', " ", base)
    return kindle_name_for(" ".join(base.split()) or "book")


# -- the library ---------------------------------------------------------------------------------------------

class Shelf:
    def __init__(self, data_dir: Path, db: Database, drive: Drive | None = None,
                 kindle_factory: Callable[[KindleConfig], Any] | None = None,
                 probe: Callable[[KindleConfig], bool] | None = None):
        self.data_dir = data_dir
        self.db = db
        self.root = data_dir / "library"
        for sub in ("covers", "tmp", "removed", "cache"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        self.drive = drive or Drive(data_dir)
        self.kindle_factory = kindle_factory or Kindle
        self.probe = probe or reachable
        self.config = ShelfConfig.load(data_dir)
        self._run_lock = threading.Lock()
        self._wanted = threading.Event()
        self._stop = threading.Event()
        self._trigger = ""
        self._auto_skipped: set[str] = set()
        self.state: dict[str, Any] = {
            "running": False, "stage": "", "done": 0, "total": 0, "message": "",
            "kindle_online": None, "kindle_seen": None, "blocked": [], "last": self._last_run(),
        }

    # -- records -------------------------------------------------------------------------------------------

    def books(self, include_deleted: bool = False) -> list[dict[str, Any]]:
        where = "" if include_deleted else "WHERE deleted IS NULL"
        return self.db.query(f"SELECT * FROM books {where} ORDER BY added DESC")

    def book(self, book_id: str) -> dict[str, Any] | None:
        return self.db.one("SELECT * FROM books WHERE id=? AND deleted IS NULL", (book_id,))

    def _insert(self, **fields: Any) -> str:
        now = time.time()
        row = {"id": uuid.uuid4().hex[:16], "added": now, "updated": now, **fields}
        cols = ", ".join(row)
        self.db.execute(f"INSERT INTO books ({cols}) VALUES ({', '.join('?' for _ in row)})", tuple(row.values()))
        return row["id"]

    def _update(self, book_id: str, **fields: Any) -> None:
        fields["updated"] = time.time()
        sets = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE books SET {sets} WHERE id=?", (*fields.values(), book_id))

    def cover_path(self, book_id: str) -> Path:
        if not book_id.isalnum():
            raise ValueError("bad book id")
        return self.root / "covers" / f"{book_id}.jpg"

    def _save_facts(self, book_id: str, facts: dict[str, Any]) -> None:
        cover = facts.get("cover")
        if cover:
            self.cover_path(book_id).write_bytes(cover)
        self._update(book_id, title=facts["title"], authors=facts["authors"], language=facts["language"], cover=1 if cover else 0)

    def public(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"], "name": row["name"], "title": row["title"] or title_from_name(row["name"])[0],
            "authors": row["authors"], "language": row["language"], "size": row["size"], "cover": bool(row["cover"]),
            "in_drive": bool(row["drive_id"]), "on_kindle": bool(row["kindle_name"]), "want_kindle": bool(row["on_kindle"]),
            "progress": row["progress"], "added": row["added"], "job_id": row["job_id"], "updated": row["updated"],
        }

    def _last_run(self) -> dict[str, Any] | None:
        return self.db.one("SELECT id, started, finished, trigger, outcome, summary, log FROM sync_runs ORDER BY id DESC LIMIT 1")

    # -- what the user does --------------------------------------------------------------------------------

    def delete(self, book_id: str) -> None:
        """Delete a book everywhere: the next sync moves it to Drive's trash and removes it from the Kindle."""
        if self.book(book_id) is None:
            raise KeyError(book_id)
        self._update(book_id, deleted=time.time())
        self.cover_path(book_id).unlink(missing_ok=True)

    def set_on_kindle(self, book_id: str, wanted: bool) -> None:
        if self.book(book_id) is None:
            raise KeyError(book_id)
        self._update(book_id, on_kindle=1 if wanted else 0)

    def add_file(self, path: Path, name: str, job_id: str | None = None) -> dict[str, Any]:
        """Put a book into the library: uploaded to Drive now, copied to the Kindle by the next sync."""
        check_epub(path, max_entries=10000, max_unpacked_mb=1000)
        digest = md5_of(path)
        existing = self.db.one("SELECT * FROM books WHERE md5=? AND deleted IS NULL", (digest,))
        if existing is not None:
            raise ValueError(f"This book is already in the library ({existing['title'] or existing['name']})")
        facts = book_facts(path, name)
        folder = self.drive.folder(self.config.drive_folder)
        uploaded = self.drive.upload(path, name, folder)
        book_id = self._insert(md5=digest, name=name, size=path.stat().st_size, drive_id=uploaded.id, on_kindle=1, job_id=job_id)
        self._save_facts(book_id, facts)
        return self.public(self.book(book_id))

    def epub_for_download(self, book_id: str) -> tuple[Path, str]:
        row = self.book(book_id)
        if row is None or not row["drive_id"]:
            raise KeyError(book_id)
        cached = self.root / "cache" / f"{book_id}.epub"
        if not (cached.is_file() and md5_of(cached) == row["md5"]):
            tmp = cached.with_suffix(".part")
            self.drive.download(row["drive_id"], tmp)
            tmp.replace(cached)
        return cached, row["name"]

    # -- sync ----------------------------------------------------------------------------------------------

    def _set(self, **fields: Any) -> None:
        self.state.update(fields)

    def request_sync(self, trigger: str) -> None:
        """Ask the background loop to sync now (it does nothing while a sync is already running)."""
        self._trigger = trigger
        self._wanted.set()

    def start_sync(self, trigger: str, allow_deletes: bool = False) -> bool:
        """Sync in a thread of its own; False when one is already running."""
        if self.state["running"]:
            return False
        threading.Thread(target=self.sync, kwargs={"trigger": trigger, "allow_deletes": allow_deletes},
                         name="library-sync", daemon=True).start()
        return True

    def _kindle_remotes(self, kindle: Any) -> list[Remote]:
        files = kindle.listing()
        cache = {r["name"]: r for r in self.db.query("SELECT * FROM kindle_files")}
        unknown = [f.name for f in files if not (c := cache.get(f.name)) or c["size"] != f.size or c["mtime"] != f.mtime]
        if unknown:
            self._set(message=f"Checking {len(unknown)} books on the Kindle")
            digests = kindle.md5(unknown)
            for f in files:
                if f.name in digests:
                    self.db.execute("INSERT OR REPLACE INTO kindle_files (name, size, mtime, md5) VALUES (?, ?, ?, ?)",
                                    (f.name, f.size, f.mtime, digests[f.name]))
            cache = {r["name"]: r for r in self.db.query("SELECT * FROM kindle_files")}
        present = {f.name for f in files}
        for name in set(cache) - present:
            self.db.execute("DELETE FROM kindle_files WHERE name=?", (name,))
        return [Remote(f.name, f.name, cache[f.name]["md5"], f.size) for f in files if f.name in cache]

    def _book_rows(self) -> list[Book]:
        rows = self.db.query("SELECT * FROM books WHERE deleted IS NULL OR drive_id IS NOT NULL OR kindle_name IS NOT NULL")
        return [Book(r["id"], r["md5"], r["name"], r["drive_id"], r["kindle_name"], bool(r["on_kindle"]), r["deleted"] is not None)
                for r in rows]

    def preview(self) -> dict[str, Any]:
        """What a sync would do now, without doing it (the dry run)."""
        return self.sync(trigger="preview", dry_run=True)

    def sync(self, trigger: str = "manual", allow_deletes: bool = False, dry_run: bool = False) -> dict[str, Any]:
        if not self._run_lock.acquire(blocking=False):
            return {"outcome": "busy"}
        started = time.time()
        lines: list[str] = []
        summary: dict[str, Any] = {}
        outcome = "ok"
        if not dry_run:
            self._set(running=True, stage="drive", done=0, total=0, message="Reading Google Drive", blocked=[])
        try:
            with contextlib.ExitStack() as stack:
                folder = self.drive.folder(self.config.drive_folder)
                drive_files = [Remote(f.id, f.name, f.md5, f.size) for f in self.drive.listing(folder)]
                kindle = None
                kindle_files: list[Remote] | None = None
                if self.config.kindle.configured:
                    if not dry_run:
                        self._set(stage="kindle", message="Connecting to the Kindle")
                    try:
                        kindle = stack.enter_context(self.kindle_factory(self.config.kindle))
                        kindle_files = self._kindle_remotes(kindle)
                        self._set(kindle_online=True, kindle_seen=time.time())
                    except KindleUnreachable as exc:
                        kindle = None
                        self._set(kindle_online=False)
                        lines.append(str(exc))
                result = plan(self._book_rows(), drive_files, kindle_files, allow_deletes=allow_deletes)
                summary = {"drive": len(drive_files), "kindle": None if kindle_files is None else len(kindle_files),
                           "steps": _count(result)}
                if dry_run:
                    return {"outcome": "preview", "summary": summary, "steps": [_describe(s) for s in result.steps],
                            "notes": result.notes, "blocked": result.blocked,
                            "deletes": [b.name for b in result.external_deletes]}
                if result.blocked:
                    outcome = "blocked"
                    names = [self._title(b.id) or b.name for b in result.external_deletes]
                    self._set(blocked=names)
                    lines.append("Stopped: " + ("; ".join(result.notes) or
                                 f"{len(names)} books would be deleted everywhere. Confirm in the library to go ahead."))
                    return {"outcome": outcome, "summary": summary}
                failures = self._carry_out(result, folder, kindle, kindle_files, lines)
                if kindle is not None:
                    self._refresh_progress(kindle)
                    self._keep_plugin(kindle, lines)
                    with contextlib.suppress(KindleError, OSError):
                        kindle.mark_done()
                lines.extend(result.notes)
                outcome = "partial" if failures else "ok"
                summary["failures"] = failures
                return {"outcome": outcome, "summary": summary}
        except DriveNotConnected as exc:
            outcome = "failed"
            lines.append(str(exc))
            return {"outcome": outcome, "error": str(exc)}
        except (DriveError, KindleError, OSError) as exc:
            outcome = "failed"
            lines.append(str(exc))
            log.warning("Library sync failed: %s", exc)
            return {"outcome": outcome, "error": str(exc)}
        finally:
            if not dry_run:
                run_id = self.db.execute(
                    "INSERT INTO sync_runs (started, finished, trigger, outcome, summary, log) VALUES (?, ?, ?, ?, ?, ?)",
                    (started, time.time(), trigger, outcome, json.dumps(summary), json.dumps(lines[-200:], ensure_ascii=False)),
                ).lastrowid
                self.db.execute("DELETE FROM sync_runs WHERE id < ?", (run_id - 200,))
                self._set(running=False, stage="", message="", last=self._last_run())
            self._run_lock.release()

    def _title(self, book_id: str) -> str:
        row = self.db.one("SELECT title FROM books WHERE id=?", (book_id,))
        return row["title"] if row else ""

    def _carry_out(self, result: Plan, folder: str, kindle: Any, kindle_files: list[Remote] | None, lines: list[str]) -> int:
        taken = {f.name for f in kindle_files or []}
        tmp = self.root / "tmp"
        work = [s for s in result.steps if s.kind != "link"]
        self._set(stage="sync", done=0, total=len(work))
        failures = 0
        for step in result.steps:
            if step.kind == "link":
                self._link(step, kindle is not None)
                continue
            label = self._label(step)
            self._set(message=label)
            try:
                self._step(step, folder, kindle, taken, tmp, lines)
            except (DriveNotConnected, KindleUnreachable):
                raise
            except (DriveError, KindleError, OSError, ValueError) as exc:
                failures += 1
                lines.append(f"Failed: {label}: {exc}")
                log.warning("Library sync step failed (%s): %s", label, exc)
            finally:
                for leftover in tmp.glob("*"):
                    leftover.unlink(missing_ok=True)
            self._set(done=self.state["done"] + 1)
        return failures

    def _label(self, step: Step) -> str:
        name = (step.book.name if step.book else None) or (step.drive.name if step.drive else None) or (step.kindle.name if step.kindle else "")
        verbs = {"purge": "Deleting", "delete": "Deleting", "upload": "Uploading to Drive", "copy": "Copying to the Kindle",
                 "unkindle": "Removing from the Kindle", "new_from_kindle": "Uploading to Drive",
                 "new_from_drive": "Adding", "trash_duplicate": "Removing a duplicate of", "forget": "Forgetting"}
        return f"{verbs.get(step.kind, step.kind)} {re.sub(r'.epub$', '', name, flags=re.I)}"

    def _link(self, step: Step, kindle_known: bool) -> None:
        b = step.book
        fields: dict[str, Any] = {"drive_id": step.drive.key if step.drive else b.drive_id}
        if kindle_known:
            fields["kindle_name"] = step.kindle.name if step.kindle else None
        self._update(b.id, **fields)

    def _keep_sdr(self, name: str, data: bytes | None) -> None:
        if data:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            (self.root / "removed" / f"{stamp} {kindle_name_for(name)[:-5]}.metadata.lua").write_bytes(data)

    def _step(self, step: Step, folder: str, kindle: Any, taken: set[str], tmp: Path, lines: list[str]) -> None:
        b, d, k = step.book, step.drive, step.kindle
        if step.kind in ("purge", "delete"):
            if d is not None:
                self.drive.trash(d.key)
            if k is not None:
                self._keep_sdr(k.name, kindle.remove(k.name))
                taken.discard(k.name)
            fields: dict[str, Any] = {"drive_id": None}
            if kindle is not None:
                fields["kindle_name"] = None
            if step.kind == "delete":
                fields["deleted"] = time.time()
                self.cover_path(b.id).unlink(missing_ok=True)
            self._update(b.id, **fields)
            if step.kind == "delete":
                lines.append(f"Deleted {b.name} everywhere ({step.reason})")
            return
        if step.kind == "forget":
            self._update(b.id, deleted=time.time(), drive_id=None, kindle_name=None)
            return
        if step.kind == "trash_duplicate":
            self.drive.trash(d.key)
            lines.append(f"Moved a duplicate of {d.name} to Drive's trash")
            return
        if step.kind == "unkindle":
            self._keep_sdr(k.name, kindle.remove(k.name))
            taken.discard(k.name)
            self._update(b.id, kindle_name=None)
            lines.append(f"Removed {b.name} from the Kindle")
            return
        if step.kind in ("upload", "new_from_kindle"):
            local = tmp / "book.epub"
            kindle.download(k.name, local)
            if md5_of(local) != k.md5:
                raise KindleError(f"{k.name} changed while it was being read")
            uploaded = self.drive.upload(local, k.name, folder)
            if step.kind == "upload":
                self._update(b.id, drive_id=uploaded.id, kindle_name=k.name)
            else:
                book_id = self._insert(md5=k.md5, name=k.name, size=local.stat().st_size, drive_id=uploaded.id,
                                       kindle_name=k.name, on_kindle=1)
                self._save_facts(book_id, book_facts(local, k.name))
            lines.append(f"Uploaded {k.name} to Google Drive")
            return
        if step.kind in ("copy", "new_from_drive"):
            local = tmp / "book.epub"
            self.drive.download(d.key, local)
            if md5_of(local) != d.md5:
                raise DriveError(f"{d.name} arrived damaged from Google Drive")
            book_id = b.id if b else None
            if book_id is None:
                book_id = self._insert(md5=d.md5, name=kindle_name_for(d.name), size=local.stat().st_size, drive_id=d.key,
                                       kindle_name=k.name if k else None, on_kindle=1)
                self._save_facts(book_id, book_facts(local, d.name))
                lines.append(f"Added {d.name} from Google Drive")
            if kindle is not None and k is None and (b is None or b.on_kindle):
                name = kindle.free_name(kindle_name_for(b.name if b else d.name), taken)
                mtime = kindle.upload(local, name)
                taken.add(name)
                self.db.execute("INSERT OR REPLACE INTO kindle_files (name, size, mtime, md5) VALUES (?, ?, ?, ?)",
                                (name, local.stat().st_size, mtime, d.md5))
                self._update(book_id, kindle_name=name, drive_id=d.key)
                lines.append(f"Copied {name} to the Kindle")
            return
        raise ValueError(f"unknown step {step.kind}")

    def _refresh_progress(self, kindle: Any) -> None:
        rows = self.db.query("SELECT id, kindle_name FROM books WHERE deleted IS NULL AND kindle_name IS NOT NULL")
        try:
            progress = kindle.progress([r["kindle_name"] for r in rows])
        except (KindleError, OSError):
            return
        for r in rows:
            if r["kindle_name"] in progress:
                self.db.execute("UPDATE books SET progress=? WHERE id=?", (progress[r["kindle_name"]], r["id"]))

    # -- the wake-up plugin --------------------------------------------------------------------------------

    def plugin_files(self) -> dict[str, bytes]:
        files = {p.name: p.read_bytes() for p in PLUGIN_SOURCE.iterdir() if p.is_file()}
        minutes = int(round(self.config.wake_hours * 60))
        files["librarysync.conf"] = f"interval_minutes={minutes}\nwindow_seconds=180\n".encode()
        files["version.txt"] = f"{PLUGIN_VERSION}-{minutes}\n".encode()
        return files

    def _keep_plugin(self, kindle: Any, lines: list[str]) -> None:
        """Install, update or remove the wake-up plugin to match the settings."""
        if not PLUGIN_SOURCE.is_dir():
            return
        try:
            installed = kindle.plugin_version()
            if self.config.wake_hours > 0:
                wanted = self.plugin_files()["version.txt"].decode().strip()
                if installed != wanted:
                    kindle.install_plugin(self.plugin_files())
                    lines.append("Installed the wake-up plugin on the Kindle (it starts with KOReader's next start)")
            elif installed:
                kindle.remove_plugin()
                lines.append("Removed the wake-up plugin from the Kindle")
        except (KindleError, OSError) as exc:
            lines.append(f"Could not update the wake-up plugin: {exc}")

    def _auto_add_jobs(self) -> int:
        """Put finished conversions whose upload asked for it ("Add to my library when done") into the library."""
        added = 0
        rows = self.db.query("SELECT id, title, authors, filename, options FROM jobs WHERE status='done' AND kind IN ('pdf','epub') "
                             "AND id NOT IN (SELECT job_id FROM books WHERE job_id IS NOT NULL)")
        for row in rows:
            if not (row.get("options") or {}).get("add_to_library") or row["id"] in self._auto_skipped:
                continue
            path = self.data_dir / "jobs" / row["id"] / "book.epub"
            if not path.is_file():
                continue
            try:
                self.add_file(path, name_for(row["title"] or Path(row["filename"]).stem, row["authors"]), row["id"])
                added += 1
            except ValueError:  # already in the library
                self._auto_skipped.add(row["id"])
            except (DriveError, UploadRejected, OSError) as exc:
                log.warning("Could not add finished book %s to the library: %s", row["id"], exc)
        if added:
            self._wanted.set()  # copy it to the Kindle
            self._trigger = "added finished books"
        return added

    # -- by itself -----------------------------------------------------------------------------------------

    def start_background(self) -> None:
        threading.Thread(target=self._background, name="library-background", daemon=True).start()
        self._wanted.set()  # look at once, rather than after the first probe interval

    def stop(self) -> None:
        self._stop.set()
        self._wanted.set()

    def _background(self) -> None:
        last_kindle = 0.0
        last_drive = 0.0
        was_online = False
        while not self._stop.is_set():
            wanted = self._wanted.wait(timeout=PROBE_SECONDS)
            self._wanted.clear()
            if self._stop.is_set():
                return
            if self.drive.connected:
                self._auto_add_jobs()
            online = self.probe(self.config.kindle)  # also for the page, before Drive is connected
            now = time.time()
            self._set(kindle_online=online)
            if online:
                self._set(kindle_seen=now)
            if not self.drive.connected or (not wanted and not self.config.auto):
                was_online = online
                continue
            if wanted:
                trigger = self._trigger or "requested"
            elif online and (not was_online or now - last_kindle > AWAKE_SYNC_SECONDS):
                trigger = "kindle awake"
            elif not online and now - last_drive > DRIVE_SYNC_SECONDS:
                trigger = "drive check"
            else:
                trigger = ""
            was_online = online
            if not trigger or (self.state["blocked"] and not wanted):
                continue
            self._trigger = ""
            result = self.sync(trigger=trigger)
            last_drive = time.time()
            if online and result.get("outcome") in ("ok", "partial"):
                last_kindle = time.time()


def _count(result: Plan) -> dict[str, int]:
    counts: dict[str, int] = {}
    for s in result.steps:
        counts[s.kind] = counts.get(s.kind, 0) + 1
    return counts


def _describe(step: Step) -> dict[str, Any]:
    return {"kind": step.kind, "reason": step.reason, "book": step.book.name if step.book else None,
            "drive": step.drive.name if step.drive else None, "kindle": step.kindle.name if step.kindle else None}


# -- the web API (local mode) --------------------------------------------------------------------------------

class SyncBody(BaseModel):
    allow_deletes: bool = False


class KindleBody(BaseModel):
    on: bool


class SettingsBody(BaseModel):
    host: str = ""
    port: int = 2222
    user: str = "root"
    key: str = ""
    folder: str = "/mnt/us/documents/KOreaderbooks"
    drive_folder: str = "Kindle Books"
    auto: bool = True
    wake_hours: float = 3.0


def router(shelf: Shelf, settings: Any, library: Any) -> APIRouter:
    api = APIRouter()

    def status() -> dict[str, Any]:
        cfg = shelf.config
        last = shelf.state["last"]
        return {
            "drive": {"configured": shelf.drive.configured, "connected": shelf.drive.connected,
                      "account": shelf.drive.account, "folder": cfg.drive_folder},
            "kindle": {"configured": cfg.kindle.configured, "host": cfg.kindle.host, "folder": cfg.kindle.folder,
                       "online": shelf.state["kindle_online"], "seen": shelf.state["kindle_seen"]},
            "sync": {k: shelf.state[k] for k in ("running", "stage", "done", "total", "message", "blocked")},
            "last": last,
            "settings": {**asdict(cfg.kindle), "drive_folder": cfg.drive_folder, "auto": cfg.auto, "wake_hours": cfg.wake_hours},
        }

    @api.get("/api/library")
    def get_library() -> dict[str, Any]:
        return {**status(), "books": [shelf.public(r) for r in shelf.books()]}

    @api.get("/api/library/status")
    def get_status() -> dict[str, Any]:
        return status()

    @api.post("/api/library/sync")
    def sync_now(body: SyncBody) -> dict[str, Any]:
        if not shelf.drive.connected:
            raise HTTPException(409, "Connect Google Drive first")
        shelf.start_sync("manual" if not body.allow_deletes else "confirmed deletions", allow_deletes=body.allow_deletes)
        return status()

    @api.get("/api/library/preview")
    def preview() -> dict[str, Any]:
        if not shelf.drive.connected:
            raise HTTPException(409, "Connect Google Drive first")
        return shelf.preview()

    @api.get("/api/library/books/{book_id}/cover")
    def cover(book_id: str) -> FileResponse:
        try:
            path = shelf.cover_path(book_id)
        except ValueError:
            raise HTTPException(404, "No cover") from None
        if not path.is_file():
            raise HTTPException(404, "No cover")
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})

    @api.get("/api/library/books/{book_id}/epub")
    def download(book_id: str) -> FileResponse:
        try:
            path, name = shelf.epub_for_download(book_id)
        except KeyError:
            raise HTTPException(404, "No such book") from None
        except DriveError as exc:
            raise HTTPException(502, str(exc)) from None
        return FileResponse(path, media_type="application/epub+zip", filename=name)

    @api.delete("/api/library/books/{book_id}")
    def delete(book_id: str) -> dict[str, Any]:
        try:
            shelf.delete(book_id)
        except KeyError:
            raise HTTPException(404, "No such book") from None
        if shelf.drive.connected:
            shelf.start_sync("deleted a book") or shelf.request_sync("deleted a book")
        return status()

    @api.post("/api/library/books/{book_id}/kindle")
    def kindle(book_id: str, body: KindleBody) -> dict[str, Any]:
        try:
            shelf.set_on_kindle(book_id, body.on)
        except KeyError:
            raise HTTPException(404, "No such book") from None
        if shelf.drive.connected:
            shelf.start_sync("kindle choice") or shelf.request_sync("kindle choice")
        return shelf.public(shelf.book(book_id))

    def add(path: Path, name: str, job_id: str | None = None) -> dict[str, Any]:
        if not shelf.drive.connected:
            raise HTTPException(409, "Connect Google Drive first")
        try:
            book = shelf.add_file(path, name, job_id)
        except UploadRejected as exc:
            raise HTTPException(400, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        except DriveError as exc:
            raise HTTPException(502, str(exc)) from None
        shelf.start_sync("added a book") or shelf.request_sync("added a book")
        return book

    @api.post("/api/library/books")
    async def upload(file: UploadFile = File(...)) -> dict[str, Any]:
        name = kindle_name_for(Path((file.filename or "book.epub").replace("\\", "/")).name)
        tmp = shelf.root / "tmp" / f"upload-{uuid.uuid4().hex}.epub"
        size = 0
        with open(tmp, "wb") as fh:
            while chunk := await file.read(1 << 20):
                size += len(chunk)
                if size > MAX_BOOK_MB * 1048576:
                    fh.close()
                    tmp.unlink(missing_ok=True)
                    raise HTTPException(413, f"The book is larger than {MAX_BOOK_MB} MB")
                fh.write(chunk)
        try:
            return add(tmp, name)
        finally:
            tmp.unlink(missing_ok=True)

    @api.post("/api/jobs/{job_id}/library")
    def add_job(job_id: str) -> dict[str, Any]:
        job = library.get(job_id)
        if job is None:
            raise HTTPException(404, "No such book")
        path = library.epub_path(job)
        if job.kind not in ("pdf", "epub") or job.status != "done" or not path.is_file():
            raise HTTPException(409, "The EPUB is not ready")
        return add(path, name_for(job.title or Path(job.filename).stem, job.authors), job.id)

    @api.post("/api/library/settings")
    def save_settings(body: SettingsBody) -> dict[str, Any]:
        if not 0 <= body.wake_hours <= 48:
            raise HTTPException(400, "Wake-up interval must be between 0 and 48 hours")
        if not body.folder.startswith("/"):
            raise HTTPException(400, "The Kindle folder must be a full path such as /mnt/us/documents/KOreaderbooks")
        shelf.config = ShelfConfig(
            kindle=KindleConfig(host=body.host.strip(), port=body.port, user=body.user.strip() or "root",
                                key=body.key.strip(), folder=body.folder.rstrip("/")),
            drive_folder=body.drive_folder.strip() or "Kindle Books", auto=body.auto, wake_hours=body.wake_hours,
        )
        shelf.config.save(shelf.data_dir)
        return status()

    @api.get("/api/drive/connect")
    def connect() -> RedirectResponse:
        try:
            return RedirectResponse(shelf.drive.auth_url(f"{settings.base_url}/api/drive/callback"))
        except DriveError as exc:
            raise HTTPException(409, str(exc)) from None

    @api.get("/api/drive/callback")
    def callback(request: Request) -> Any:
        params = request.query_params
        if params.get("error"):
            return _message_page("Google Drive was not connected", f"Google said: {params['error']}")
        try:
            shelf.drive.finish(params.get("code", ""), params.get("state", ""))
        except DriveError as exc:
            return _message_page("Google Drive was not connected", str(exc))
        shelf.start_sync("connected Google Drive")
        return RedirectResponse("/#library")

    @api.post("/api/drive/disconnect")
    def disconnect() -> dict[str, Any]:
        shelf.drive.disconnect()
        return status()

    return api


def main(argv: list[str] | None = None) -> int:
    """pdf2epub-sync: sync the library from the command line, or show what a sync would do (--dry-run)."""
    import argparse
    import sys

    from .settings import Settings

    p = argparse.ArgumentParser(prog="pdf2epub-sync", description="Sync the book library: Google Drive and the Kindle.")
    p.add_argument("--dry-run", action="store_true", help="only show what would happen")
    p.add_argument("--allow-deletes", action="store_true", help="go ahead even when many books would be deleted")
    args = p.parse_args(argv)
    if sys.stdout.encoding.lower() != "utf-8":
        sys.stdout.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.WARNING)
    data_dir = Settings.from_env(web=False).data_dir
    shelf = Shelf(data_dir, Database(data_dir / "pdf2epub.db"))
    if not shelf.drive.connected:
        print("Google Drive is not connected: open the app's Library page and click Connect Google Drive.")
        return 2
    if args.dry_run:
        result = shelf.preview()
        if "error" in result:
            print(f"error: {result['error']}")
            return 1
        s = result["summary"]
        kindle = "unreachable" if s["kindle"] is None else f"{s['kindle']} books"
        print(f"Google Drive: {s['drive']} books · Kindle: {kindle}")
        for step in result["steps"]:
            what = step["book"] or step["drive"] or step["kindle"]
            print(f"  {step['kind']:<16} {what}  ({step['reason']})" if step["reason"] else f"  {step['kind']:<16} {what}")
        for note in result["notes"]:
            print(f"  note: {note}")
        if result["blocked"]:
            print("BLOCKED: too many deletions; run with --allow-deletes to go ahead")
        if not result["steps"]:
            print("Everything is in sync.")
        return 0
    result = shelf.sync(trigger="command line", allow_deletes=args.allow_deletes)
    last = shelf.state["last"] or {}
    for line in last.get("log") or []:
        print(line)
    print(f"Result: {result.get('outcome')}")
    return 0 if result.get("outcome") == "ok" else 1


def _message_page(title: str, text: str) -> HTMLResponse:
    from html import escape

    return HTMLResponse(f"<!doctype html><meta charset=utf-8><title>{escape(title)}</title>"
                        f"<body style='font:16px system-ui;margin:40px'><h1>{escape(title)}</h1><p>{escape(text)}</p>"
                        f"<p><a href='/#library'>Back to the library</a></p>", status_code=400)
