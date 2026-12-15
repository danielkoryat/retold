# Audiobooks

A finished book (a PDF converted here, or an EPUB uploaded and enriched) can be read aloud into an M4B
audiobook: one file with chapter marks, the cover and the title, which audiobook apps (Apple Books,
BookPlayer, Smart AudioBook Player, VLC) open as a book. Hebrew and English.

"Edit details" on a finished audiobook changes its title, author and cover. They are written into the M4B's
tags (mutagen, in `web/m4b.py`), so the sound, chapter marks and read-along text stay as they are, and saving
takes a second or two even for a 400 MB book.

## Voices

| Engine | What it is | Speed on a laptop (RTX 2000 Ada) | On the site's server (2 ARM cores) | License |
|---|---|---|---|---|
| **BlueTTS** (default) | Open-source model by the authors of Phonikud. Natural Hebrew; reads numbers, dates and English words inside Hebrew. Voices: Noa, Lily, Daniel, Adam. | about 7x faster than real time on the GPU (2.5x on the processor alone) | about half of real time | Code MIT; the model files state no license |
| **Chatterbox** | Resemble AI's open multilingual model, on the GPU. Livelier, slower. Its voices copy BlueTTS's voices of the same name from a short recording. | about real time | not offered (no GPU) | MIT |
| **Deepdub** | Online Hebrew and English voices, including the Hebrew storyteller Flavio. Sends book text to Deepdub and uses account credits. | depends on service and network | only when a key is configured | Commercial service; account charges may apply |
| **F5-TTS Hebrew** | Hebrew model with the local male Voice B audition reference. | roughly 2.5x real time in a short test | not offered | Model Apache-2.0; reference from Google FLEURS (CC BY 4.0) |
| **Gemini (Google)** | Google's Gemini 3.8 Flash TTS: expressive, natural narration in Hebrew and English. Two Israeli narrators designed for it (male and female) and six of Gemini's own voices. Sends book text to Google. | about 3x faster than real time, plus waits for Google's limits | only when a key is configured | Google's terms; free tier: Google may use what is sent, and requests per day are limited |
| **Microsoft Edge voices** | Microsoft's online read-aloud voices (Hila and Avri in Hebrew; Ava, Andrew, Sonia and Ryan in English). | many times faster than real time | the same | Free, but an unofficial use of Microsoft's service that may change or stop |

A 200-page book is about 300,000 letters: roughly 7 hours of Hebrew audio (5 in English). With BlueTTS on
it takes about 1 hour to make on the laptop's GPU (3 on its processor) and about 13 on the server; with
Chatterbox on the laptop about 7 to 8. The voice worker measures its own speed on every chapter and the site
bases its estimates on that.

Speed (80% to 120%) changes how fast the narrator reads; the dialog plays a sample of each voice at that speed.

To read part of a book, choose **Chapters → Choose chapters** in the audiobook dialog and select one or more sections. They are read in book order into one M4B. The list is prepared by the same EPUB reader as the audiobook; the selected text determines the job's size and time estimate. If the EPUB changes after loading the list, load it again.

The reader follows the EPUB spine and table of contents, including named anchors and clearly labeled chapter headings. Some EPUBs have incomplete or incorrect contents metadata and may expose multiple chapters as one section. It skips marked notes, navigation, images, tables and explicit late reference sections; unmarked notes may be read, and text inside tables is not read. Number-heavy sections and unmarked numeric superscripts are kept rather than silently discarded. Review the chapter list and sample the result for a particular book; extraction and pronunciation cannot be guaranteed for every EPUB.

F5-TTS is available on this computer when `voice-lab/.venv-f5` and `voice-lab/f5-data` are present, and needs an NVIDIA GPU. It runs in its own persistent process using the locally cached models and reference recording; it does not send book text to a service. The Hebrew model is intended for Hebrew, and English passages may be pronounced less reliably. The first paragraph includes model loading time. Restart the local app and its voice worker after installation for the option to appear. The test setup can be recreated with `voice-lab/f5_download.py` and the F5, Phonikud, Vocos and CUDA PyTorch dependencies; Google FLEURS supplies the Voice B reference (`17355769841973090536.wav`).

F5 offers Standard (16 sampling steps), Balanced (12) and Fast (8). Balanced and Fast trade quality for speed: listen to their samples and try a short chapter first. The initial speed estimate is approximate; the worker replaces it with measured book throughput. Existing jobs retain the quality they were created with.

Gemini uses the voice worker's own key if it has one, else the book owner's Google AI Studio key from AI keys, which the site sends with the job (on the public site the voice container has no key of its own). The worker's own key: on Windows the generic credential `pdf2epub/gemini` in Windows Credential Manager (`cmdkey /generic:pdf2epub/gemini /user:key /pass:<key>`), elsewhere `GEMINI_API_KEY`. A request carries up to 7,000 letters (about 8 minutes of speech), with the book's opening, chapter titles and headings read inside the passages, so a 200-page book is about 30–40 requests. On the free tier Google allows only about 10 requests a day; the worker waits out a minute limit, and when the day's requests are used up it waits as long as Google says (or until midnight Pacific time) and continues, so a long book takes several days unless billing is on. Every passage it has made is kept in `models/gemini/cache`, so a stopped chapter does not ask again for what is done. The two designed narrators are created in the key's project on first use (their ids are kept in `models/gemini/voices.json`). With billing on, a 200-page book costs about $5 (December 2026 prices).

Deepdub requires a key on the voice worker. On Windows the worker reads the generic credential `pdf2epub/deepdub` from Windows Credential Manager; on other systems set `DEEPDUB_API_KEY` in the worker's environment. `DEEPDUB_REGION=eu` selects the EU endpoint (default `us`); keys are region-specific. The app never puts the key into audiobook options. The published Deepdub voice presets are fixed for now. Account limits, credits and potential charges apply. Network timeouts are not automatically retried because an earlier request may already have incurred charges.

## How it works

```
web app                                                   voice worker
"Make audiobook" ─► audio job ─► the conversion worker
                                  reads the EPUB: chapters,
                                  paragraphs, language
                                  (narration.py, script.json)
                                        │
                                        ▼ waits for voices
        /api/voice  ◄── claim, text, progress, upload ──  pdf2epub-voice (voice-worker/)
                                        │                 reads each chapter, builds the M4B
                                        ▼
                               "Download audiobook"
```

Where the voices are made:

* **The public site** makes them on its own server, in the `voice` container next to the web app
  (`deploy/compose.yaml`, image `voice-worker/Dockerfile`): BlueTTS and the Edge voices. The server has no
  GPU, so Chatterbox is not offered there.
* **The local app** (the desktop shortcut) makes them on your computer: it starts the voice worker when it
  starts and stops it when its window is closed, so Chatterbox can use the GPU. Nothing runs in the
  background when the app is closed.
* **A stuck worker** (nothing read for 20 minutes: a library once hung for good while loading) stops with
  exit code 3 and is started again, by the local app or by Docker on the server; the site queues the book
  again and it continues from its finished chapters.

* **The text** (`src/pdf2epub/narration.py`) comes from the EPUB, so converted and uploaded books are read
  the same way. Chapters follow the book's contents, including entries that point into the middle of a file.
  Left out: the contents page and front matter before the first chapter, footnotes and the marks pointing to
  them, page numbers, tables and pictures. A scene break becomes a pause. Each paragraph is read in its own
  language, so an English quotation in a Hebrew book is read in English.
* **The voice worker** (`voice-worker/`, its own Python 3.12 environment: Chatterbox and Docling need
  different versions of the same libraries) talks to the web app over its API. It reads one chapter at a time
  and keeps finished chapters, so a job interrupted by sleep or a restart continues where it stopped (the site
  gives such jobs ten attempts). It keeps Windows awake while it reads. The site's dialog only offers the
  engines a running voice worker has. The audiobook is mono AAC at 48 kbit/s (about 21 MB
  per hour), uploaded in parts of 45 MB because Cloudflare refuses larger requests.
* **Security.** The voice API uses its own token (`PDF2EPUB_VOICE_TOKEN`), not a browser session, and only
  the worker that claimed a job may report on it. The worker never sees the uploaded files, only the text to
  read and the cover; on the server its container has no access to the data volume and holds no other
  secret. Without a token the API is off on the public site; the local app accepts the worker from the same
  computer without one.
* **Who may use it**: `PDF2EPUB_AUDIOBOOKS=admins` (the default) gives the voices made on the server's own processor
  to admins only; `everyone` opens them to everyone signed in with Google (never guests), with
  `PDF2EPUB_AUDIOBOOKS_PER_DAY` (default 1) and `PDF2EPUB_MAX_AUDIOBOOK_CHARS` (default 1,500,000 letters, about 30
  hours); `off` hides audiobooks. **Gemini's voices** are made with the user's own Google AI Studio key (the same
  key as the AI book tools, see [ai-books.md](ai-books.md)), so they are open to everyone signed in unless audiobooks
  are off. The voice worker gets the book owner's key with the job (never stored at its end). When Google's daily
  requests are used up it hands the book back with the reset time (`/api/voice/jobs/<id>/pause`): the book waits
  until then and continues from its finished passages, or, if the user turned that off, stops with the reset time
  suggested.

## Setting up

**On the server** nothing extra: `deploy/deploy.sh` builds the voice image and copies
`PDF2EPUB_VOICE_TOKEN` from `secrets.env` into `voice.env`, the only setting the voice container gets. To
create the token:

```bash
echo "PDF2EPUB_VOICE_TOKEN=$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')" >> secrets.env
```

**For the local app (Windows)**: needs [uv](https://docs.astral.sh/uv/), ffmpeg on PATH, and for Chatterbox an
NVIDIA GPU with 8 GB (BlueTTS uses the GPU too when there is one). From this repository:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install-voice-worker.ps1
```

It installs `voice-worker\` (a few GB the first time; models download on first use). `-NoChatterbox` skips
Chatterbox. With an NVIDIA GPU it also puts the GPU build of ONNX Runtime in
`voice-worker\.venv\onnxruntime-gpu` for BlueTTS (see `voice-worker/src/pdf2epub_voice/gpu.py`); `check` says
whether BlueTTS runs on the GPU or the processor. From then on the desktop shortcut (or `pdf2epub-web`) starts the worker along with the app;
`pdf2epub-web --no-voice-worker` leaves it off.

Useful commands (`uv run --project voice-worker pdf2epub-voice ...`):

* `check`: engines, GPU, ffmpeg, where the config and log are;
* `say "שלום" --engine blue --voice noa -o hello.mp3`: try a voice;
* `run --once`: read one waiting book from the local app and exit;
* `samples --out src/pdf2epub/web/static/voices`: make the voice samples the site plays.

The admin dashboard shows when each worker was last seen and which engines it has.
