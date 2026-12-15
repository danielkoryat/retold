"""Book translation, OCR correction and modernizing engine (bookai.py), with a fake provider."""
import re
import zipfile
from io import BytesIO

from pdf2epub import bookai
from pdf2epub.ai import AiSettings, ProviderChain, ProviderUnavailable


def _epub(paragraphs: list[str], lang: str = "en") -> bytes:
    body = "".join(f"<p>{p}</p>" for p in paragraphs)
    xhtml = ('<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
             f'<head><title>c</title></head><body><h1>Chapter One</h1>{body}</body></html>')
    nav = ('<?xml version="1.0" encoding="utf-8"?>\n<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
           '<head><title>nav</title></head><body><nav epub:type="toc"><ol><li><a href="c1.xhtml">Chapter One</a></li></ol></nav></body></html>')
    opf = ('<?xml version="1.0" encoding="utf-8"?><package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
           f'<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>A Book</dc:title><dc:language>{lang}</dc:language>'
           '<dc:identifier id="id">x</dc:identifier></metadata><manifest>'
           '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
           '<item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
           '<spine><itemref idref="nav"/><itemref idref="c1"/></spine></package>')
    out = BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip")
        z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                   '<rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr("OEBPS/content.opf", opf)
        z.writestr("OEBPS/nav.xhtml", nav)
        z.writestr("OEBPS/c1.xhtml", xhtml)
    return out.getvalue()


class FakeClient:
    label, model = "Fake", "fake-1"

    def __init__(self, parallel=1):
        self.requests = 0
        self.parallel = parallel


class FakeChain(ProviderChain):
    """Answers like a translation model: one Hebrew paragraph per source paragraph, markers kept."""

    def __init__(self, behaviour=None, parallel=1):
        self.clients = [FakeClient(parallel)]
        self.index = 0
        self.behaviour = behaviour or (lambda src: self.hebrew(src))
        self.calls = []

    @staticmethod
    def hebrew(src: str) -> str:
        # same markers and sentence ends, Hebrew words of about the same length
        return re.sub(r"[A-Za-z]+", lambda m: "א" * max(1, len(m.group(0)) - 1), src)

    def chat(self, system, user, max_tokens=4096):
        self.calls.append((system, user))
        self.clients[0].requests += 1
        n = int(re.search(r"has (\d+) paragraph", system).group(1))
        paras = [p for p in re.split(r"\n\s*\n", user) if p.strip() and not p.startswith("(For context")]
        assert len(paras) == n
        return "\n\n".join(self.behaviour(p) for p in paras), self.clients[0]


def _texts(epub: bytes) -> list[str]:
    z = zipfile.ZipFile(BytesIO(epub))
    s = z.read("OEBPS/c1.xhtml").decode("utf-8")
    return [re.sub(r"<[^>]+>", "", m) for m in re.findall(r"<(?:p|h1)\b[^>]*>(.*?)</(?:p|h1)>", s, re.S)]


def test_translation_keeps_structure_markup_and_sets_hebrew(tmp_path):
    data = _epub(["He said <i>nothing</i> at all. She waited.", "The second paragraph is here. It is short."])
    out, report = bookai.run("translate", data, FakeChain(), tmp_path / "cache.json", title="ספר")
    z = zipfile.ZipFile(BytesIO(out))
    c1 = z.read("OEBPS/c1.xhtml").decode("utf-8")
    assert "<i>" in c1 and 'dir="rtl"' in c1 and "<!DOCTYPE html>" in c1
    assert all(re.search(r"[֐-׿]", t) for t in _texts(out))
    assert report.changed == 3 and not report.flagged
    assert "אאאאאא" in z.read("OEBPS/nav.xhtml").decode("utf-8")  # the contents entry follows the heading
    opf = z.read("OEBPS/content.opf").decode("utf-8")
    assert "<dc:language>he</dc:language>" in opf and "ספר" in opf


def test_translation_resumes_from_cache(tmp_path):
    data = _epub(["One paragraph. Two sentences.", "Another paragraph here."])
    chain = FakeChain()
    bookai.run("translate", data, chain, tmp_path / "cache.json", title="x")
    first = len(chain.calls)
    again = FakeChain()
    bookai.run("translate", data, again, tmp_path / "cache.json", title="x")
    assert first >= 1 and len(again.calls) == 0  # everything came from the cache


def test_bad_paragraph_is_retried_alone_and_flagged(tmp_path):
    data = _epub(["Good paragraph here. Fine.", "This one fails. It has several sentences. Really. Truly. Yes."])

    def behaviour(src):
        return "קצר" if src.startswith("This one") else FakeChain.hebrew(src)
    chain = FakeChain(behaviour)
    out, report = bookai.run("translate", data, chain, tmp_path / "cache.json", title="x")
    assert any("This one" in user and "Good" not in user for _, user in chain.calls)  # retried on its own
    assert report.flagged and report.flagged[0]["problem"].startswith("too short")


def test_added_quotes_are_removed_when_the_source_has_none(tmp_path):
    assert bookai.strip_added_quotes("He said, I am blind.", 'הוא אמר: "אני עיוור". המו"ל הודה.') == "הוא אמר, אני עיוור. המו\"ל הודה."


def test_ocr_correction_accepts_small_fixes_and_rejects_rewrites(tmp_path):
    data = _epub(["הילד הלך לבית הםפר עם אמו.", "זהו משפט שהמודל ישכתב לגמרי."], lang="he")

    def behaviour(src):
        if "הםפר" in src:
            return src.replace("הםפר", "הספר")
        return "טקסט אחר לחלוטין שאין לו קשר."
    out, report = bookai.run("ocrfix", data, FakeChain(behaviour), tmp_path / "cache.json")
    texts = _texts(out)
    assert "הספר" in texts[1] and texts[2] == "זהו משפט שהמודל ישכתב לגמרי."
    assert report.changed == 1 and {"before": "הםפר", "after": "הספר"} in report.samples


def test_provider_chain_moves_on_when_one_is_unavailable(tmp_path):
    settings = AiSettings(tmp_path)
    settings.save({"cohere": {"key": "k1"}, "nvidia": {"key": "k2"}})
    chain = ProviderChain(settings, ["google", "cohere", "nvidia"], "translate")
    assert [c.label for c in chain.clients] == ["Cohere", "NVIDIA"] and chain.skipped  # google: no key

    def refuse(*a, **k):
        raise ProviderUnavailable("quota used up")
    chain.clients[0].chat = refuse
    chain.clients[1].chat = lambda *a, **k: "שלום"
    text, client = chain.chat("s", "u")
    assert text == "שלום" and client.label == "NVIDIA"


def test_settings_never_expose_keys(tmp_path):
    s = AiSettings(tmp_path)
    s.save({"cohere": {"key": "cohere_secret_value_1234", "models": {"translate": "my-model"}}})
    pub = {p["id"]: p for p in s.public()}
    assert pub["cohere"]["has_key"] and pub["cohere"]["key_hint"] == "…1234"
    assert "cohere_secret" not in str(pub) and pub["cohere"]["models"]["translate"] == "my-model"
    assert pub["local"]["ready"] and not pub["google"]["ready"]


def test_translate_and_ocrfix_jobs_through_the_app(tmp_path, monkeypatch):
    import time as _time

    from fastapi.testclient import TestClient

    from pdf2epub import ai
    from pdf2epub.web.server import create_app
    from pdf2epub.web.worker import run_action

    app = create_app(tmp_path, start_worker=False)
    c = TestClient(app)
    db, library = app.state.db, app.state.library

    def done_book(data, lang):
        job = c.post("/api/jobs", files={"file": ("book.epub", data, "application/epub+zip")}, data={"review": "false"}).json()
        path = library.dir(job["id"])
        (path / "book.epub").write_bytes(data)
        db.update_job(job["id"], status="done", pending=None, language=lang, title="A Book")
        return job["id"]

    english = done_book(_epub(["She opened the door. He waited.", "Second paragraph here."]), "en")
    hebrew = done_book(_epub(["הילד הלך לבית הםפר."], lang="he"), "he")

    # Keys are saved locally and never shown again.
    c.post("/api/ai/providers", json={"cohere": {"key": "cohere_test_key_9999"}})
    assert "cohere_test_key" not in c.get("/api/ai/providers").text
    assert c.post(f"/api/jobs/{hebrew}/translate", json={"providers": ["cohere"]}).status_code == 400
    assert c.post(f"/api/jobs/{english}/ocrfix", json={"providers": ["cohere"]}).status_code == 400

    def fake_chat(self, system, user, max_tokens=4096, temperature=0.3):
        self.requests += 1
        paras = [p for p in user.split("\n\n") if not p.startswith("(For context")]
        if "proofreader" in system:
            return "\n\n".join(p.replace("הםפר", "הספר") for p in paras)
        return "\n\n".join(FakeChain.hebrew(p) for p in paras)
    monkeypatch.setattr(ai.ChatClient, "chat", fake_chat)

    for source, task in ((english, "translate"), (hebrew, "ocrfix")):
        job = c.post(f"/api/jobs/{source}/{task}", json={"providers": ["google", "cohere"], "title": "ספר"}).json()
        assert job["status"] == "queued" and job["pending"] == task
        row = db.claim_job("ai", actions=("translate", "ocrfix"))
        assert row["id"] == job["id"]
        run_action(app.state.settings, db, library, job["id"])
        done = c.get(f"/api/jobs/{job['id']}").json()
        assert done["status"] == "done", done
        assert done["report"]["ai"]["changed"] >= 1 and done["report"]["ai"]["providers"] == {"Cohere": done["report"]["ai"]["providers"]["Cohere"]}
        assert c.get(f"/api/jobs/{job['id']}/epub").status_code == 200

    # A provider that refuses: the job fails with its paragraphs kept, and "Try again" queues the same job.
    def refuse(self, *a, **k):
        raise ai.ProviderUnavailable("Cohere: quota used up")
    monkeypatch.setattr(ai.ChatClient, "chat", refuse)
    job = c.post(f"/api/jobs/{english}/translate", json={"providers": ["cohere"]}).json()
    db.claim_job("ai", actions=("translate", "ocrfix"))
    run_action(app.state.settings, db, library, job["id"])
    failed = c.get(f"/api/jobs/{job['id']}").json()
    assert failed["status"] == "failed" and "Try again" in failed["error"]
    again = c.post(f"/api/jobs/{job['id']}/retry").json()
    assert again["status"] == "queued" and again["pending"] == "translate"
    _time.sleep(0)


def test_ocr_merge_keeps_only_spelling_level_word_fixes():
    src = "הוא הביט אל הלְגוּנה. בהרתזאור בודדת לוהשות על פני המים."
    out = "הוא הביט אל הלגונה. הרטז בודדת לוחשות על פני המים."
    text, accepted, rejected = bookai.merge_corrections(src, out)
    assert {"before": "לוהשות", "after": "לוחשות"} in accepted       # a misread letter (ה/ח): fixed
    assert "הלְגוּנה." in text and "בהרתזאור" in text                 # vowel marks removed / a different word: refused
    assert rejected >= 1
    joined, ok, _ = bookai.merge_corrections("הספר נמצא בבית ה ספר.", "הספר נמצא בבית הספר.")
    assert joined == "הספר נמצא בבית הספר." and ok                     # a wrongly split word: joined
    same, none, _ = bookai.merge_corrections("השנים עברו והמכנסים נקרעו.", "השניים עברו והמכנסיים נקרעו.")
    assert same == "השנים עברו והמכנסים נקרעו." and not none          # spelling style is left alone


# ------------------------------------------------------------------------------------------- modernizing


def test_modernize_problem_checks_what_a_rewrite_must_keep():
    src = "אסכם איפוא ואומר, כי הנסיך החכם חייב להתבסס על מה שלו.2 כך נאמר בשנת 1513."
    good = "אסכם אפוא ואומר: הנסיך החכם חייב להתבסס על מה ששלו.2 כך נאמר בשנת 1513."
    assert bookai.modernize_problem(src, good) is None
    assert bookai.modernize_problem(src, good.replace(".2", ".")) == "number 2 missing"   # a footnote mark lost
    assert bookai.modernize_problem(src, "אסכם.").startswith("too short")
    assert bookai.modernize_problem("הוא אמר ⟨1⟩Dieu sait⟨2⟩ בחיוך רב מאוד.", "הוא אמר בחיוך רב מאוד מאוד.") == "foreign words missing"
    assert bookai.modernize_problem("מלה ⟨1⟩מודגשת⟨2⟩ כאן בתוך המשפט.", "מילה מודגשת כאן בתוך המשפט.") == "formatting markers"


def test_modernize_rewrites_and_lists_paragraphs_that_lose_something(tmp_path):
    long_old = "המשפט הזה ארוך למדי ונכתב בלשון ישנה, ואין המודל מצליח לשכתבו כראוי בשום אופן. " * 3
    data = _epub(["דרוש איפוא לנסיך שידע היטב את <i>דרכו</i>. כך כתב³ אז.",
                  "והמסתפקים להיות רק כאריות אינם מבינים זאת.2 כלומר כך.", long_old.strip()], lang="he")

    def behaviour(src):
        if src.startswith("והמסתפקים"):
            return src.replace(".2", ".")  # always drops the footnote mark
        if src.startswith("המשפט"):
            return "קצר מדי."  # always fails: the paragraph keeps its text
        return src.replace("איפוא", "אפוא").replace("³", "³")
    chain = FakeChain(behaviour)
    out, report = bookai.run("modernize", data, chain, tmp_path / "cache.json")
    texts = _texts(out)
    assert "אפוא" in texts[1] and "<i>" in zipfile.ZipFile(BytesIO(out)).read("OEBPS/c1.xhtml").decode("utf-8")
    assert texts[2] == "והמסתפקים להיות רק כאריות אינם מבינים זאת. כלומר כך."     # used, and listed to check
    assert texts[3] == long_old.strip()                                               # kept as it was, listed
    assert any(user.startswith("והמסתפקים") and "דרוש" not in user for _, user in chain.calls)  # retried on its own
    problems = sorted(f["problem"] for f in report.flagged)
    assert problems == ["kept unchanged (no rewrite passed the checks)", "number 2 missing"]
    assert report.changed == 2 and report.samples
    assert "contemporary" in chain.calls[0][0]


def test_superscript_footnote_marks_count_as_the_same_number(tmp_path):
    data = _epub(["דנתי בכך במקום אחר.1 אדון איפוא רק במונארכיות, ועם זאת אעיין בדרכים למשול בהן."], lang="he")
    chain = FakeChain(lambda src: src.replace(".1", ".¹").replace("איפוא", "אפוא"))
    out, report = bookai.run("modernize", data, chain, tmp_path / "cache.json")
    assert "אחר.1 אדון אפוא" in _texts(out)[1] and not report.flagged


def test_modernize_sends_several_requests_at_once_and_keeps_order(tmp_path):
    import threading
    import time as _time
    paragraphs = [f"פסקה מספר {n} נכתבה איפוא בלשון ישנה מאוד, וכך היא נשארה עד היום הזה. " * 12 for n in range(12)]
    data = _epub(paragraphs, lang="he")
    active, peak, lock = [0], [0], threading.Lock()

    def behaviour(src):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        _time.sleep(0.05)
        with lock:
            active[0] -= 1
        return src.replace("איפוא", "אפוא")
    out, report = bookai.run("modernize", data, FakeChain(behaviour, parallel=4), tmp_path / "cache.json")
    texts = _texts(out)[1:]
    assert peak[0] > 1 and peak[0] <= 4
    assert [re.search(r"\d+", t).group(0) for t in texts] == [str(n) for n in range(12)]
    assert all("אפוא" in t and "איפוא" not in t for t in texts)


def test_parallel_job_that_runs_out_of_providers_keeps_what_finished(tmp_path):
    import threading
    paragraphs = [f"פסקה {n} איפוא ארוכה למדי, " * 60 for n in range(10)]
    data = _epub(paragraphs, lang="he")
    count, lock = [0], threading.Lock()

    def behaviour(src):
        with lock:
            count[0] += 1
            n = count[0]
        if n > 4:
            raise ProviderUnavailable("quota used up")
        return src.replace("איפוא", "אפוא")
    cache = tmp_path / "cache.json"
    try:
        bookai.run("modernize", data, FakeChain(behaviour, parallel=3), cache)
        raise AssertionError("expected the quota error")
    except ProviderUnavailable:
        pass
    kept = [v for v in bookai.Cache(cache).data.values() if "פסקה" in v]
    assert 1 <= len(kept) <= 4                     # the finished paragraphs are cached for "Try again"
    again = FakeChain(lambda src: src.replace("איפוא", "אפוא"), parallel=3)
    out, report = bookai.run("modernize", data, again, cache)
    assert report.changed == 10 and len(again.calls) == 10 - len(kept)


def test_saving_settings_does_not_pin_default_models(tmp_path):
    s = AiSettings(tmp_path)
    defaults = {p["id"]: p["default_models"] for p in s.public()}
    s.save({"nvidia": {"key": "nvapi-test-key-1234", "models": defaults["nvidia"]}})
    assert "models" not in s.load()["nvidia"] or not s.load()["nvidia"]["models"]
    assert s.client("nvidia", "modernize").model == "nvidia/nemotron-3-ultra-550b-a55b"
    assert s.client("nvidia", "modernize").parallel > 1


def test_modernize_job_through_the_app(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from pdf2epub import ai
    from pdf2epub.web.server import create_app
    from pdf2epub.web.worker import run_action

    app = create_app(tmp_path, start_worker=False)
    c = TestClient(app)
    db, library = app.state.db, app.state.library

    def done_book(data, lang):
        job = c.post("/api/jobs", files={"file": ("book.epub", data, "application/epub+zip")}, data={"review": "false"}).json()
        (library.dir(job["id"]) / "book.epub").write_bytes(data)
        db.update_job(job["id"], status="done", pending=None, language=lang, title="הנסיך")
        return job["id"]

    english = done_book(_epub(["She opened the door."]), "en")
    hebrew = done_book(_epub(["דרוש איפוא לנסיך שידע היטב את דרכו.", "פסקה שנייה איפוא."], lang="he"), "he")
    c.post("/api/ai/providers", json={"nvidia": {"key": "nvapi-test-key-9999"}})
    assert c.post(f"/api/jobs/{english}/modernize", json={"providers": ["nvidia"]}).status_code == 400

    def fake_chat(self, system, user, max_tokens=4096, temperature=0.3):
        assert "contemporary Israeli Hebrew" in system and max_tokens > 0
        self.requests += 1
        return "\n\n".join(p.replace("איפוא", "אפוא") for p in user.split("\n\n"))
    monkeypatch.setattr(ai.ChatClient, "chat", fake_chat)
    job = c.post(f"/api/jobs/{hebrew}/modernize", json={"providers": ["nvidia"]}).json()
    assert job["status"] == "queued" and job["pending"] == "modernize" and "modern Hebrew" in job["title"]
    assert db.claim_job("ai", actions=("translate", "ocrfix", "modernize"))["id"] == job["id"]
    run_action(app.state.settings, db, library, job["id"])
    done = c.get(f"/api/jobs/{job['id']}").json()
    assert done["status"] == "done", done
    assert done["report"]["ai"]["changed"] == 2 and done["report"]["ai"]["providers"] == {"NVIDIA": 1}


def test_a_provider_that_stops_answering_is_retried_with_pauses_then_given_up(monkeypatch):
    from pdf2epub import ai
    calls = []

    def hang(req, timeout):
        calls.append(timeout)
        raise TimeoutError("The read operation timed out")
    monkeypatch.setattr(ai.urllib.request, "urlopen", hang)
    monkeypatch.setattr(ai.ChatClient, "OUTAGE_PAUSES", (0, 0, 0))
    client = ai.ChatClient("nvidia", "NVIDIA", "https://example.invalid/v1", "m", "k", timeout=300)
    try:
        client.chat("s", "u")
        raise AssertionError("expected ProviderUnavailable")
    except ai.ProviderUnavailable as exc:
        assert "not answering" in str(exc)
    assert calls == [300] * 4  # the first try and one after each pause


def test_noteref_links_survive_a_rewrite_and_a_lost_formatting(tmp_path):
    note = '<a epub:type="noteref" class="noteref" id="ref-note-2" href="#note-2">*</a>'
    data = _epub([f"אף שהיו במפלגות איפוא מנהיגים, {note} תמיד עצרו אותם שני דברים.",
                  f"פסקה שנייה איפוא, {note.replace('-2', '-3')} והמודל מאבד את הסימנים שלה."], lang="he")

    def behaviour(src):
        out = src.replace("איפוא", "אפוא")
        return re.sub(r"⟨\d+⟩", "", out) if "שנייה" in src else out
    out, report = bookai.run("modernize", data, FakeChain(behaviour), tmp_path / "cache.json")
    c1 = zipfile.ZipFile(BytesIO(out)).read("OEBPS/c1.xhtml").decode("utf-8")
    assert 'id="ref-note-2"' in c1 and 'epub:type="noteref"' in c1      # kept in place
    assert 'id="ref-note-3"' in c1 and report.formatting_dropped == 1    # markers lost: the link target is kept


def test_rewrite_keeps_the_number_label_of_a_note():
    assert bookai._tidy_rewrite("8) יוליאנוס דלה רוברה, חשמן.", "יוליאנוס דלה רוברה, הקרדינל.") == "8) יוליאנוס דלה רוברה, הקרדינל."
    assert bookai._tidy_rewrite("⟨1⟩3)⟨2⟩ הנזיר סאבונארולה.", "3) הנזיר סבונרולה.") == "⟨1⟩3)⟨2⟩ הנזיר סבונרולה."
    assert bookai._tidy_rewrite("כתב על כך במקום אחר.1 ועוד.", "כתב על כך במקום אחר.¹ ועוד.") == "כתב על כך במקום אחר.1 ועוד."
    assert bookai._tidy_rewrite("ב־1500 שלח המלך.", "בשנת 1500 שלח המלך.") == "בשנת 1500 שלח המלך."
