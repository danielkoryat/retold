"""The book library: Google Drive kept in step with the Kindle (shelfplan.py decides, shelf.py carries it out).
Drive and the Kindle are replaced by in-memory fakes; the books are real (small) EPUB files."""

from __future__ import annotations

import hashlib
import io
import itertools
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pdf2epub.web.db import Database
from pdf2epub.web.drive import DriveFile
from pdf2epub.web.kindle import Kindle, KindleConfig, KindleFile, KindleUnreachable, progress_of
from pdf2epub.web.server import create_app
from pdf2epub.web.shelf import Shelf, kindle_name_for, name_for, title_from_name
from pdf2epub.web.shelfplan import Book, Remote, brake, plan

KINDLE = KindleConfig(host="kindle.test", key="key", folder="/mnt/us/documents/KOreaderbooks")


def epub(title: str, author: str = "", cover: bool = True) -> bytes:
    """A minimal valid EPUB with a title, an author and (optionally) a cover picture."""
    from PIL import Image

    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        cover_item = '<item id="cover" href="cover.png" media-type="image/png" properties="cover-image"/>' if cover else ""
        z.writestr("OEBPS/content.opf", f'<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
                   f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">{title}</dc:identifier>'
                   f'<dc:title>{title}</dc:title><dc:creator>{author}</dc:creator><dc:language>he</dc:language></metadata>'
                   f'<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/>{cover_item}</manifest>'
                   f'<spine><itemref idref="c1"/></spine></package>')
        z.writestr("OEBPS/c1.xhtml", f"<html xmlns='http://www.w3.org/1999/xhtml'><body><p>{title}</p></body></html>")
        if cover:
            img = io.BytesIO()
            Image.new("RGB", (60, 90), (200, 40, 40)).save(img, "PNG")
            z.writestr("OEBPS/cover.png", img.getvalue())
    return out.getvalue()


def md5(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()


class FakeDrive:
    def __init__(self):
        self.files: dict[str, tuple[str, bytes]] = {}
        self.trashed: dict[str, tuple[str, bytes]] = {}
        self.ids = (f"d{n}" for n in itertools.count(1))
        self.configured = self.connected = True
        self.account = "reader@example.com"

    def add(self, name: str, data: bytes) -> str:
        file_id = next(self.ids)
        self.files[file_id] = (name, data)
        return file_id

    def folder(self, name: str) -> str:
        return "folder"

    def listing(self, folder: str) -> list[DriveFile]:
        return [DriveFile(i, n, md5(d), len(d)) for i, (n, d) in self.files.items()]

    def download(self, file_id: str, dest: Path) -> None:
        dest.write_bytes(self.files[file_id][1])

    def upload(self, src: Path, name: str, folder: str) -> DriveFile:
        data = Path(src).read_bytes()
        file_id = self.add(name, data)
        return DriveFile(file_id, name, md5(data), len(data))

    def trash(self, file_id: str) -> None:
        if file_id in self.files:
            self.trashed[file_id] = self.files.pop(file_id)

    def names(self) -> list[str]:
        return sorted(n for n, _ in self.files.values())


class FakeKindle(Kindle):
    """The Kindle's books folder, in memory. Set `online = False` to make it sleep."""

    def __init__(self):
        super().__init__(KINDLE)
        self.books: dict[str, bytes] = {}
        self.sdr: dict[str, bytes] = {}
        self.online = True
        self.done_marks = 0
        self.plugin: dict[str, bytes] = {}
        self.clock = itertools.count(1000)

    def factory(self, cfg: KindleConfig) -> "FakeKindle":
        return self

    def __enter__(self):
        if not self.online:
            raise KindleUnreachable("asleep")
        return self

    def __exit__(self, *exc):
        return None

    def listing(self) -> list[KindleFile]:
        return [KindleFile(n, len(d), 1) for n, d in self.books.items()]

    def md5(self, names):
        return {n: md5(self.books[n]) for n in names}

    def download(self, name, dest):
        dest.write_bytes(self.books[name])

    def upload(self, src, name):
        assert name not in self.books
        self.books[name] = Path(src).read_bytes()
        return 1

    def remove(self, name):
        self.books.pop(name, None)
        return self.sdr.pop(name, None)

    def progress(self, names):
        return {n: progress_of(self.sdr[n].decode()) for n in names if n in self.sdr}

    def mark_done(self):
        self.done_marks += 1

    def plugin_version(self):
        return self.plugin.get("version.txt", b"").decode().strip()

    def install_plugin(self, files):
        self.plugin = dict(files)

    def remove_plugin(self):
        self.plugin = {}

    def names(self) -> list[str]:
        return sorted(self.books)


@pytest.fixture
def world(tmp_path: Path):
    drive, kindle = FakeDrive(), FakeKindle()
    db = Database(tmp_path / "pdf2epub.db")
    shelf = Shelf(tmp_path, db, drive=drive, kindle_factory=kindle.factory, probe=lambda cfg: kindle.online)
    shelf.config.kindle = KINDLE
    return shelf, drive, kindle


# -- the plan ------------------------------------------------------------------------------------------------

def test_plan_first_sync_uploads_kindle_books_and_copies_drive_books():
    drive = [Remote("d1", "A.epub", "aaa")]
    kindle = [Remote("B.epub", "B.epub", "bbb"), Remote("A copy.epub", "A copy.epub", "aaa")]
    p = plan([], drive, kindle)
    kinds = sorted((s.kind, (s.drive or s.kindle).name) for s in p.steps)
    # A is already on the Kindle under another name: recognised by its content, not copied again.
    assert kinds == [("new_from_drive", "A.epub"), ("new_from_kindle", "B.epub")]
    assert p.steps[0].kindle and p.steps[0].kindle.name == "A copy.epub"


def test_plan_deleted_on_the_kindle_is_deleted_everywhere():
    books = [Book("1", "aaa", "A.epub", drive_id="d1", kindle_name="A.epub")]
    p = plan(books, [Remote("d1", "A.epub", "aaa")], [])
    assert not p.steps or p.blocked  # an empty folder with books on it: blocked as a precaution
    p = plan(books + [Book("2", "bbb", "B.epub", "d2", "B.epub")],
             [Remote("d1", "A.epub", "aaa"), Remote("d2", "B.epub", "bbb")], [Remote("B.epub", "B.epub", "bbb")])
    assert [(s.kind, s.book.id, s.reason) for s in p.steps] == [("delete", "1", "deleted on the Kindle")]
    assert p.steps[0].drive.key == "d1"  # so it goes to Drive's trash


def test_plan_deleted_in_drive_is_deleted_everywhere_and_waits_for_a_sleeping_kindle():
    books = [Book("1", "aaa", "A.epub", "d1", "A.epub"), Book("2", "bbb", "B.epub", "d2", "B.epub")]
    drive = [Remote("d2", "B.epub", "bbb")]
    p = plan(books, drive, [Remote("A.epub", "A.epub", "aaa"), Remote("B.epub", "B.epub", "bbb")])
    assert [(s.kind, s.book.id, s.kindle.name) for s in p.steps] == [("delete", "1", "A.epub")]
    asleep = plan(books, drive, None)
    assert [(s.kind, s.book.id, s.kindle) for s in asleep.steps] == [("delete", "1", None)]


def test_plan_tombstone_removes_leftovers_and_never_brings_the_book_back():
    gone = Book("1", "aaa", "A.epub", drive_id=None, kindle_name="A.epub", deleted=True)
    kindle = [Remote("A.epub", "A.epub", "aaa")]
    p = plan([gone], [], kindle)
    assert [(s.kind, s.kindle.name) for s in p.steps] == [("purge", "A.epub")]
    assert not [s for s in plan([gone], [], None).steps if s.kind.startswith("new")]  # asleep: waits, adds nothing


def test_plan_remove_from_kindle_keeps_the_book():
    b = Book("1", "aaa", "A.epub", "d1", "A.epub", on_kindle=False)
    p = plan([b], [Remote("d1", "A.epub", "aaa")], [Remote("A.epub", "A.epub", "aaa")])
    assert [s.kind for s in p.steps] == ["unkindle"]
    b.kindle_name = None
    assert plan([b], [Remote("d1", "A.epub", "aaa")], []).steps == []


def test_plan_duplicates_in_drive_go_to_the_trash():
    drive = [Remote("d1", "A.epub", "aaa"), Remote("d2", "A (1).epub", "aaa")]
    p = plan([], drive, [])
    assert sorted(s.kind for s in p.steps) == ["new_from_drive", "trash_duplicate"]


def test_plan_brake_on_mass_deletion():
    books = [Book(str(i), f"m{i}", f"{i}.epub", f"d{i}", f"{i}.epub") for i in range(10)]
    kindle = [Remote(f"{i}.epub", f"{i}.epub", f"m{i}") for i in range(10)]
    p = plan(books, [], kindle)  # Drive folder looks empty: 10 deletions
    assert p.blocked and len(p.external_deletes) == 10
    assert not plan(books, [], kindle, allow_deletes=True).blocked
    assert brake(4, 100) and not brake(1, 13) and brake(2, 4)


def test_names():
    assert title_from_name("הזר - אלבר קאמי.epub") == ("הזר", "אלבר קאמי")
    assert title_from_name("Piranesi.epub") == ("Piranesi", "")
    assert name_for("A/B: C?", "Ann") == "A B C - Ann.epub"
    long = kindle_name_for("א" * 300 + ".epub")
    assert long.endswith(".epub") and len(long.encode()) <= 240
    assert progress_of('["percent_finished"] = 0.4712,') == pytest.approx(0.4712)
    assert Kindle(KINDLE).free_name("A.epub", {"a.epub", "A (2).epub"}) == "A (3).epub"


# -- syncing -------------------------------------------------------------------------------------------------

def test_first_sync_adopts_the_kindle_books_without_duplicates(world):
    shelf, drive, kindle = world
    kindle.books["הזר - אלבר קאמי.epub"] = epub("הזר", "אלבר קאמי")
    kindle.books["Piranesi.epub"] = epub("Piranesi", "Susanna Clarke", cover=False)
    drive.add("Dune - Frank Herbert.epub", epub("Dune", "Frank Herbert"))
    kindle.sdr["Piranesi.epub"] = b'["percent_finished"] = 0.25,'

    assert shelf.sync()["outcome"] == "ok"
    assert drive.names() == ["Dune - Frank Herbert.epub", "Piranesi.epub", "הזר - אלבר קאמי.epub"]
    assert kindle.names() == drive.names()
    books = {b["title"]: b for b in map(shelf.public, shelf.books())}
    assert books["הזר"]["authors"] == "אלבר קאמי" and books["הזר"]["cover"]
    assert books["Piranesi"]["progress"] == 0.25 and not books["Piranesi"]["cover"]
    assert all(b["in_drive"] and b["on_kindle"] for b in books.values())
    assert kindle.done_marks == 1

    assert shelf.preview()["steps"] == []  # a second sync has nothing to do
    assert shelf.sync()["outcome"] == "ok" and drive.names() == kindle.names()


def test_delete_in_the_app_while_the_kindle_sleeps(world):
    shelf, drive, kindle = world
    kindle.books["A.epub"] = epub("A")
    kindle.books["B.epub"] = epub("B")
    kindle.sdr["A.epub"] = b'["percent_finished"] = 0.5,'
    shelf.sync()
    a = next(b for b in shelf.books() if b["name"] == "A.epub")

    kindle.online = False
    shelf.delete(a["id"])
    assert shelf.sync()["outcome"] == "ok"
    assert drive.names() == ["B.epub"] and "A.epub" in kindle.books  # Drive now, the Kindle later
    assert [b["name"] for b in shelf.books()] == ["B.epub"]

    kindle.online = True  # it wakes up still holding A: removed, not uploaded again
    shelf.sync()
    assert kindle.names() == ["B.epub"] and drive.names() == ["B.epub"]
    kept = list((shelf.root / "removed").iterdir())
    assert len(kept) == 1 and kept[0].read_bytes() == b'["percent_finished"] = 0.5,'


def test_deleting_on_the_kindle_or_in_drive_deletes_everywhere(world):
    shelf, drive, kindle = world
    names = [f"{c}.epub" for c in "ABCDEFGHIJ"]
    for name in names:
        kindle.books[name] = epub(name[0])
    shelf.sync()
    del kindle.books["A.epub"]  # deleted in KOReader
    b_id = next(i for i, (n, _) in drive.files.items() if n == "B.epub")
    drive.trash(b_id)  # deleted on the Drive website
    assert shelf.sync()["outcome"] == "ok"
    assert kindle.names() == drive.names() == names[2:]
    assert any(n == "A.epub" for n, _ in drive.trashed.values())
    assert len(shelf.books()) == 8


def test_mass_deletion_needs_confirmation(world):
    shelf, drive, kindle = world
    for n in range(6):
        kindle.books[f"{n}.epub"] = epub(str(n))
    shelf.sync()
    drive.files.clear()  # e.g. the folder was moved away
    assert shelf.sync()["outcome"] == "blocked"
    assert len(kindle.books) == 6 and len(shelf.state["blocked"]) == 6
    assert shelf.sync(allow_deletes=True)["outcome"] == "ok"
    assert kindle.books == {}


def test_remove_from_kindle_and_back(world):
    shelf, drive, kindle = world
    kindle.books["A.epub"] = epub("A")
    shelf.sync()
    a = shelf.books()[0]
    shelf.set_on_kindle(a["id"], False)
    shelf.sync()
    assert kindle.books == {} and drive.names() == ["A.epub"] and shelf.public(shelf.book(a["id"]))["want_kindle"] is False
    shelf.set_on_kindle(a["id"], True)
    shelf.sync()
    assert kindle.names() == ["A.epub"]


def test_add_a_book_and_the_plugin_is_installed(world, tmp_path):
    shelf, drive, kindle = world
    path = tmp_path / "new.epub"
    path.write_bytes(epub("New book", "Someone"))
    book = shelf.add_file(path, "New book - Someone.epub")
    assert drive.names() == ["New book - Someone.epub"] and book["title"] == "New book"
    with pytest.raises(ValueError):
        shelf.add_file(path, "again.epub")
    shelf.sync()
    assert kindle.names() == ["New book - Someone.epub"]
    assert kindle.plugin["librarysync.conf"].startswith(b"interval_minutes=180")
    assert b"WakeupMgr" in kindle.plugin["main.lua"] or b"wakeup_mgr" in kindle.plugin["main.lua"]


# -- the web API ---------------------------------------------------------------------------------------------

def test_library_api(tmp_path):
    app = create_app(tmp_path, start_worker=False)
    shelf = app.state.shelf
    drive, kindle = FakeDrive(), FakeKindle()
    shelf.drive, shelf.kindle_factory, shelf.probe = drive, kindle.factory, lambda cfg: True
    shelf.config.kindle = KINDLE
    kindle.books["A - Ann.epub"] = epub("A", "Ann")
    client = TestClient(app)

    assert client.get("/api/info").json()["library"] is True
    shelf.sync()
    data = client.get("/api/library").json()
    assert data["drive"]["connected"] and [b["title"] for b in data["books"]] == ["A"]
    book = data["books"][0]
    assert client.get(f"/api/library/books/{book['id']}/cover").headers["content-type"] == "image/jpeg"
    assert client.get(f"/api/library/books/{book['id']}/epub").content == kindle.books["A - Ann.epub"]

    res = client.post("/api/library/books", files={"file": ("B - Bob.epub", epub("B", "Bob"), "application/epub+zip")})
    assert res.status_code == 200 and res.json()["title"] == "B"
    settle()
    assert kindle.names() == ["A - Ann.epub", "B - Bob.epub"]  # the sync the upload started copied it over
    assert client.post("/api/library/books", files={"file": ("x.epub", b"not an epub", "application/epub+zip")}).status_code == 400

    assert client.delete(f"/api/library/books/{book['id']}").status_code == 200
    settle()
    assert [b["title"] for b in client.get("/api/library").json()["books"]] == ["B"]
    assert kindle.names() == ["B - Bob.epub"] and drive.names() == ["B - Bob.epub"]
    assert client.delete("/api/library/books/nope").status_code == 404


def settle() -> None:
    """Wait for the sync threads the API started."""
    import threading

    for t in threading.enumerate():
        if t.name == "library-sync":
            t.join(timeout=10)


# -- the Drive client, against a fake Google API ----------------------------------------------------------------

def test_drive_client_against_a_fake_google(tmp_path):
    import json as _json
    import time as _time

    import httpx

    from pdf2epub.web.drive import Drive, DriveNotConnected

    (tmp_path / "drive-client.json").write_text(_json.dumps({"installed": {
        "client_id": "cid", "client_secret": "secret", "token_uri": "https://oauth2.test/token",
        "auth_uri": "https://accounts.test/auth"}}))
    files: dict[str, dict] = {}
    seen: list[str] = []
    book = epub("Drive book")

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(f"{req.method} {req.url.path}")
        if req.url.host == "oauth2.test":
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            if form["grant_type"] == "authorization_code":
                return httpx.Response(200, json={"access_token": "a1", "refresh_token": "r1", "expires_in": 3600,
                                                 "scope": "https://www.googleapis.com/auth/drive"})
            return httpx.Response(200, json={"access_token": "a2", "expires_in": 3600})
        if req.url.path.endswith("/about"):
            return httpx.Response(200, json={"user": {"emailAddress": "me@example.com"}})
        if req.url.path == "/drive/v3/files" and req.method == "GET":
            q = req.url.params["q"]
            if "mimeType = 'application/vnd.google-apps.folder'" in q:
                return httpx.Response(200, json={"files": [f for f in files.values() if f.get("folder")]})
            items = [f for f in files.values() if not f.get("folder") and not f.get("trashed")]
            page = req.url.params.get("pageToken")
            chunk, nxt = (items[1:], None) if page else (items[:1], "p2" if len(items) > 1 else None)
            return httpx.Response(200, json={"files": chunk, **({"nextPageToken": nxt} if nxt else {})})
        if req.url.path == "/drive/v3/files" and req.method == "POST":
            body = _json.loads(req.content)
            files["F"] = {"id": "F", "name": body["name"], "folder": True}
            return httpx.Response(200, json={"id": "F"})
        if req.url.path == "/upload/drive/v3/files" and req.method == "POST":
            return httpx.Response(200, headers={"location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=u1"})
        if req.url.path == "/upload/drive/v3/files" and req.method == "PUT":
            n = f"b{len(files)}"
            files[n] = {"id": n, "name": f"book{n}.epub", "mimeType": "application/epub+zip",
                        "md5Checksum": md5(req.content), "size": str(len(req.content))}
            return httpx.Response(200, json={"id": n, "name": files[n]["name"]})  # as Google does: no checksum
        if req.method == "PATCH":
            files[req.url.path.rsplit("/", 1)[1]]["trashed"] = True
            return httpx.Response(200, json={"id": "x"})
        if req.url.params.get("alt") == "media":
            return httpx.Response(200, content=book)
        if req.url.path.startswith("/drive/v3/files/"):
            file_id = req.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json=files.get(file_id, {"id": "F", "trashed": False}))
        return httpx.Response(404, json={"error": {"message": "nope"}})

    drive = Drive(tmp_path, transport=httpx.MockTransport(handler))
    assert drive.configured and not drive.connected
    with pytest.raises(DriveNotConnected):
        drive.listing("F")
    url = drive.auth_url("http://127.0.0.1:5050/api/drive/callback")
    state = httpx.URL(url).params["state"]
    assert "code_challenge" in url and "access_type=offline" in url
    drive.finish("code", state)
    assert drive.connected and drive.account == "me@example.com"

    folder = drive.folder("Kindle Books")
    assert folder == "F" and drive.folder("Kindle Books") == "F"
    src = tmp_path / "a.epub"
    src.write_bytes(book)
    one, two = drive.upload(src, "A.epub", folder), drive.upload(src, "B.epub", folder)
    assert one.md5 == md5(book)
    assert sorted(f.id for f in drive.listing(folder)) == sorted([one.id, two.id])  # two pages
    drive.trash(one.id)
    assert [f.id for f in drive.listing(folder)] == [two.id]
    out = tmp_path / "out.epub"
    drive.download(two.id, out)
    assert out.read_bytes() == book

    token = _json.loads((tmp_path / "drive-token.json").read_text())
    token["expires"] = _time.time() - 10  # expired: renewed with the refresh token
    (tmp_path / "drive-token.json").write_text(_json.dumps(token))
    drive.listing(folder)
    assert _json.loads((tmp_path / "drive-token.json").read_text())["access_token"] == "a2"


def test_finished_conversions_join_the_library_when_asked(world):
    import json as _json
    import time as _time

    shelf, drive, kindle = world
    for job_id, wanted in (("job1", True), ("job2", False)):
        folder = shelf.data_dir / "jobs" / job_id
        folder.mkdir(parents=True)
        (folder / "book.epub").write_bytes(epub(f"Converted {job_id}", "Writer"))
        shelf.db.execute(
            "INSERT INTO jobs (id, kind, filename, title, authors, status, created, updated, options) VALUES (?,?,?,?,?,?,?,?,?)",
            (job_id, "pdf", f"{job_id}.pdf", f"Converted {job_id}", "Writer", "done", _time.time(), _time.time(),
             _json.dumps({"add_to_library": wanted})))
    assert shelf._auto_add_jobs() == 1
    assert drive.names() == ["Converted job1 - Writer.epub"]
    assert shelf.books()[0]["job_id"] == "job1"
    assert shelf._auto_add_jobs() == 0  # only once
