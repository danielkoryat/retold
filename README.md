# Retold

**An AI toolkit for books.** Fix the OCR errors of a scanned book, translate a whole book, and turn it into an
audiobook, with clean EPUB 3 export for Kindle and other e-readers. Built for Hebrew (right-to-left) and English.

**Try it:** <https://pdf2epub.danielkoryat.com> (sign in with Google; the AI tools run on your own free API key).
It also runs as a local app on your own computer.

> Retold was called **pdf2epub**. The repository, the Python package, the commands (`pdf2epub`, `pdf2epub-web`, ...)
> and the site's address keep that name, so existing scripts, links and clones keep working.

## What it does

**AI book tools** (local app, and the site with your own key; [docs/ai-books.md](docs/ai-books.md)):

* **Fix OCR errors** in scanned Hebrew books: misread letters, wrongly split or joined words and stray characters
  are corrected, and every word change is checked, so the author's text is never rewritten.
* **Translate a book into Hebrew**: a new Hebrew edition with its chapters, formatting, contents and cover kept,
  right-to-left and Kindle-ready. Every paragraph is checked; ones that fail are retried or listed for review.
* **Modernize old Hebrew**: a new edition in contemporary Hebrew that keeps every idea, name, number and footnote.
* Free cloud providers (Google AI Studio, Cohere, NVIDIA, Mistral, OpenRouter) or a local model (Ollama, local app
  only), used in order so one provider's limit never stops a book. A book that hits a free-tier limit pauses and
  continues where it stopped.

**Audiobooks** ([docs/audiobooks.md](docs/audiobooks.md)): any finished book read aloud into an M4B with chapter marks
and the cover, in Hebrew or English. Gemini's voices (with your own key), open-source voices (BlueTTS, and
Chatterbox on a local GPU) or Microsoft's online voices.

**PDF to EPUB and EPUB repair**: born-digital **or scanned** PDFs become clean EPUB 3 books, and EPUBs you already
have are enriched.

* **Scanned pages are detected automatically** and OCR'd (Tesseract, in parallel on all CPU cores), including
  scans that carry a poor OCR layer from a phone scanner app. Works for any language Tesseract can read.
* **Real book structure**: chapters and parts with a nested table of contents, chapter breaks marked only by a
  numeral, front matter, pop-up footnotes, pictures and tables, cover from page 1; page numbers, running
  headers and watermarks removed; paragraphs split across pages joined again.
* **Right-to-left done properly**: logical text order, RTL page turning on Kindle, mixed Hebrew/English
  paragraphs.
* **Accurate chapters**: the PDF's bookmarks or the book's printed contents page are used when present, chapter
  labels ("פרק ג", "Chapter 3") are recognised and renumbered when OCR garbles them, and you can merge or split
  chapters by hand in the review step.
* **OCR clean-up** without AI: typical letter confusions (Hebrew ד/ר, ה/ח, ב/כ) fixed with a word-frequency check.
* **EPUB enrichment**: language and right-to-left fixes, a contents page, navigation landmarks, accessibility
  metadata, the cover, title and authors, and an EPUB 2 to EPUB 3 upgrade, without touching the book's own text
  and styling.
* Output validated with W3C **EPUBCheck**.

**Web UI and CLI**: a web UI with a library of everything you made (SQLite), and a CLI for conversion and EPUB
enrichment. The same app runs as a multi-user public site (`PDF2EPUB_MODE=server`).

## Status

| | |
|---|---|
| **Live** (public site and local app) | PDF to EPUB, EPUB enrichment, AI OCR correction (Hebrew), translation into Hebrew, Hebrew modernization, audiobooks |
| **Local app only** | Local AI models (Ollama), Chatterbox voices on the GPU, the CLI |
| **Experimental** | Book library on Google Drive synced with a jailbroken Kindle running KOReader ([docs/kindle-library.md](docs/kindle-library.md); the Kindle's sync-on-wake plugin is not yet tested); Book Listen, the audiobook player app in `mobile/` (Android test builds, not in an app store; iOS not built yet); voice experiments in `voice-lab/` |
| **Not supported yet** | Translating into languages other than Hebrew; AI OCR correction for other languages; old Hebrew PDFs that store text in visual (reversed) order; carrying over bold and italic from PDFs |

On the public site, the voices made on the site's own server may be limited to admins (`PDF2EPUB_AUDIOBOOKS`);
Gemini's voices work for everyone signed in, with their own key.

**Privacy**: conversion and the open-source voices run on your computer (local app) or the site's server. The AI tools
and the online voices send the book's text to the provider you choose; nothing else is sent anywhere.

## Setup

1. **Python 3.11–3.13 and [uv](https://docs.astral.sh/uv/)**, then in this folder:
   ```
   uv sync
   ```
   On Windows and Linux this installs a CUDA build of PyTorch, so Docling's layout model uses an NVIDIA GPU
   when there is one (it falls back to the CPU otherwise).
2. **Tesseract 5**, only needed for scanned PDFs. Windows: the
   [UB Mannheim installer](https://github.com/UB-Mannheim/tesseract/wiki); macOS: `brew install tesseract`;
   Debian/Ubuntu: `apt install tesseract-ocr`. Language models are downloaded automatically into
   `models/tessdata/` the first time a language is needed; the system install is never modified.
   Set `PDF2EPUB_TESSERACT` if `tesseract` is not on your PATH.
3. **Optional: EPUBCheck** (validates the output; Send-to-Kindle rejects broken EPUBs): unzip a
   [Temurin JRE](https://adoptium.net/) and [EPUBCheck](https://github.com/w3c/epubcheck/releases) into `tools/`
   (`tools/jdk-*/` and `tools/epubcheck-*/`), or point `PDF2EPUB_JAVA` / `PDF2EPUB_EPUBCHECK` at them.

## Web UI

```
uv run pdf2epub-web            # opens http://127.0.0.1:5050
uv run pdf2epub-web --port 5060 --no-browser
```

On Windows, `powershell -ExecutionPolicy Bypass -File scripts\create-desktop-shortcut.ps1` puts a **PDF to EPUB**
shortcut on the desktop: it starts the server in a minimized window and opens the page (or just opens the page
when the server is already running). Close that window to stop the server.

**PDF**: upload, follow the progress, then **review** the result before the EPUB is written: edit the title,
author and language, rename chapters, untick false chapters from the table of contents, tick several chapters
and **merge** them into one (and give it a name), or open a chapter's preview and click ✂ at any paragraph to
**start a new chapter** there. *Edit chapters* on a finished book rebuilds it from the same OCR result without
re-reading the PDF.

**EPUB**: upload an existing book to see what it lacks (language, right-to-left settings, contents page,
landmarks, accessibility metadata, cover, EPUB 3), tick the improvements you want, optionally set a new cover,
title or author, and download the enriched copy. EPUBCheck runs before and after.

**Audiobook**: *Make audiobook* on a finished book, choose the engine, voice (with a sample), speed and quality,
and download the M4B when it is ready. The voices come from the voice worker in `voice-worker/`: install it once
with `scripts\install-voice-worker.ps1` and the local app starts it whenever it runs
([docs/audiobooks.md](docs/audiobooks.md)).

**Apply local changes:** click **Restart app** in the top bar. It restarts the local server and its audiobook voice worker, then reloads the page. Wait for active uploads and jobs to finish first. This does not install updates or restart the public website.

The library (title, author, language, status, the edits you made, and the result) is stored in
`data/pdf2epub.db` (SQLite); the uploaded and produced files are kept in `data/jobs/`.

The server listens on this computer only (127.0.0.1). The default port is 5050 (5000 is often taken by macOS
AirPlay or Docker); ports 3000–3004 and 8000–8020 are refused so it never collides with other dev servers.

### As a website

`PDF2EPUB_MODE=server` turns the same app into a public site with Google sign-in, per-user libraries, monthly
page allowances, rate limits, an admin dashboard and an audit log, with conversions in a sandboxed worker
container. [docs/deploy.md](docs/deploy.md) sets it up with Docker behind Caddy and Cloudflare.

## Command line

```
uv run pdf2epub book.pdf                        # writes book.epub next to the PDF
uv run pdf2epub book.pdf -o out/book.epub --title "Title" --author "Author"
uv run pdf2epub book.pdf --pages 1-30           # quick trial on part of a book
uv run pdf2epub book.pdf --ocr-lang fra         # Latin-script scans in a language other than English
uv run pdf2epub book.pdf --ocr always           # ignore an existing (bad) text layer and OCR everything

uv run pdf2epub book.epub                       # enrich an EPUB: writes book.enriched.epub
uv run pdf2epub book.epub --inspect             # only list what the EPUB lacks
uv run pdf2epub book.epub --cover cover.jpg --lang he --no-upgrade
```

Run `uv run pdf2epub --help` for all options.

## How it works

```
PDF ─► analyse ─────► extract ─────────────────────────► clean ──────► structure ──► write EPUB
       per page:      Docling layout model (GPU):         page breaks,  chapters,     ebooklib, EPUB 3:
       text layer     headings, footnotes, pictures,      footnote      TOC, front    lang/dir, RTL spine,
       or scan?       tables, page numbers, reading order links, noise, matter,       Kindle writing mode,
                      + text from MuPDF (born-digital)    OCR letter    notes         pop-up footnotes,
                        or Tesseract (scanned)            fixes                       cover, CSS
```

* **Scanned page detection** (`analyze.py`): a page with almost no text but covered by an image is a scan.
  Text repeated on most pages (watermarks) doesn't count. Detection is per page, so mixed PDFs work.
  A scan that already carries an invisible OCR layer (scanner apps such as vFlat, Acrobat) is OCR'd again:
  such layers are often poor (vFlat stores Hebrew words backwards). `--ocr never` keeps them.
* **Chapters without headings** (`sections.py`): novels that mark chapters only with a small centred numeral
  (א, ב, ג / 1, 2, 3 / I, II) are detected from the numeral, the white space around it, or a page whose text
  starts low; numbering is repaired in sequence and restarts after a blank page or part title. Parts and their
  chapters form a nested table of contents.
* **Text source**: Docling's own PDF parser breaks Hebrew words into letters, so text always comes from MuPDF
  (born-digital) or Tesseract (scanned); Docling's layout decides what each piece of text *is*.
* **OCR** (`ocr.py`): pages rendered at ~2× the scan's resolution, Tesseract run in parallel (one process per
  core), paragraphs taken from Tesseract (it uses indentation). Pages that read badly are retried with the
  script Tesseract detects on that page (e.g. an English copyright page in a Hebrew book).
* **OCR letter fixes** (`spell.py`): a non-word that becomes a common word by swapping letters Tesseract
  confuses (Hebrew ד/ר, ה/ח, ב/כ) is corrected using a word-frequency list.
* **Language & direction** (`lang.py`): detected from the Unicode script of the text; RTL books get
  `page-progression-direction="rtl"` and Kindle's `primary-writing-mode`, and paragraphs in the other
  direction get their own `dir`.

## Known limitations

* OCR is ~99% accurate on clean scans. Foreign-script words inside a page (e.g. French in a Hebrew novel) and
  low-resolution scans produce some errors.
* Chapter detection relies on headings that open a page and are printed larger than the text; unusual
  typography can add or miss a chapter. Fix those in the web UI's review step.
* Old Hebrew PDFs that store text in *visual* (reversed) order are detected and reported, not yet fixed.
* Bold/italic formatting is not carried over yet.

## Development

```
uv run pytest -m "not slow"   # unit tests (seconds)
uv run pytest                 # + end-to-end conversions of generated PDFs (~1.5 min, uses the models)
uv run --project voice-worker pytest   # the audiobook voice worker (its own environment)
```

More background on the design decisions (and the approaches that were tried and dropped) is in
[docs/DESIGN.md](docs/DESIGN.md).

For correcting recurring Hebrew names and phrases in BlueTTS narration and
running a before/after audio comparison, see [Hebrew pronunciation](docs/HEBREW-PRONUNCIATION.md).

## License

[AGPL-3.0-or-later](LICENSE), required because PyMuPDF and EbookLib are AGPL-3.0.

Other components: Docling (MIT), Tesseract and its language models (Apache 2.0), word frequencies from
[FrequencyWords](https://github.com/hermitdave/FrequencyWords) (CC BY-SA 4.0, downloaded at run time).

Please only convert books you have the right to use.
