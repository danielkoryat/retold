# Translating, fixing and modernizing books with AI

Three actions on finished books, in the local app and on the public site (signed in with Google, with the user's
own API key; see [On the public site](#on-the-public-site)):

* **Translate to Hebrew** (books that are not in Hebrew): a new Hebrew edition with the book's chapters, formatting
  (italics, links, anchors), contents and cover; right-to-left and Kindle-ready.
* **Fix OCR errors** (Hebrew books, typically scanned PDFs): a corrected copy where misread letters, wrongly split or
  joined words and stray characters are fixed, and nothing else.
* **Modernize Hebrew** (Hebrew books): a new edition in clear, contemporary Hebrew. Old-fashioned words, grammar and
  word order are rewritten the way a modern editor would, and scanning damage (short words out of place, broken
  words, misread names) is repaired. Every idea, sentence, name, number and footnote mark is kept.

Each creates a new book in the list (download it, add it to the Kindle library, or make an audiobook of it). The
original is never changed.

## Providers

The dialog lists the AI providers in order; tick the ones to use. When one reaches its limit (a free quota, a rate
limit that does not clear, a refused key), the job continues with the next one. **Set up providers and API keys…**
opens the settings: paste a key, change a model if you like, and press **Test** (one request).

| Provider | Free tier | Translation | OCR fixes | Modernizing |
|---|---|---|---|---|
| Cohere | trial key: 1,000 requests/month, 40/minute, personal use | North Small Translate (best in our tests) | Command A | Command A (not ticked by default: it shortens) |
| Google AI Studio | free key; daily limit shown in AI Studio | Gemma 4 31B | Gemma 4 31B | Gemma 4 31B |
| NVIDIA | free API catalog, about 40/minute, no monthly quota; NVIDIA records requests | Nemotron 3 Ultra | Nemotron 3 Ultra | Nemotron 3 Ultra (best in our tests) |
| Mistral | free mode, low limits | Mistral Large | Mistral Large | Mistral Large |
| OpenRouter | free models: 20/minute, 50/day | Gemma 4 31B (free) | Gemma 4 31B (free) | Nemotron 3 Ultra (free) |
| This computer (Ollama) | unlimited, nothing leaves the computer | TranslateGemma 27B | DictaLM 3.0 12B | DictaLM 3.0 12B |

A novel of about 120,000 words takes roughly 300 requests to translate (Cohere: about 15 minutes); a local model
takes many hours. Free tiers change; some let the provider use what you send (see each provider's terms).

OCR fixing and modernizing send several requests at once when the provider allows it (NVIDIA: 8), because their
paragraphs need no running context; translation goes in order, each group with the end of the previous one.
Nemotron 3 Ultra thinks before it answers (1–2 minutes a request), so a 200-page book takes about 20 minutes and a
very long novel a few hours.

### Model comparison for modernizing (December 2026)

Tested on an OCR'd 1990s translation of *The Prince* (with scrambled word order) and a 1950s translation of
*War and Peace*:

* **Nemotron 3 Ultra** (NVIDIA): natural modern Hebrew, faithful, repairs scrambled words and misread names, keeps
  footnote marks and formatting. With thinking switched off it is faster but drops footnote marks and modernizes less.
* Kimi K3.1 Pro (NVIDIA): also very good, but often overloaded on NVIDIA's free servers.
* GLM 5.3 Flash (NVIDIA): fast; repairs word order but modernizes only lightly.
* Cohere Command A: rewrites too freely (shortened the text by 18%, dropped details and footnote marks).
* MiniMax M3.1, Inkling 2 Small: changed too little. Mistral Large 4 on NVIDIA did not answer; Step-5 spent its whole
  answer thinking.

In the local app keys are stored only in `data/ai-providers.json` on this computer, are sent only to their own
provider, and are never returned by the app's API (the settings show the last four characters). A model left at its
default is not stored, so a better default reaches existing settings.

## On the public site

Everyone signed in with Google (not guests) can use the three tools, and Gemini's audiobook voices, with **their own
API key**: the site pays for no AI. **AI keys** (top bar, or the button in the tool's dialog) lists the providers
(not Ollama) with each one's free tier, a link to the page where its key is made, the steps, a field to paste the key,
**Save and test** (one short request) and **Remove key**. Google AI Studio comes first: one free key covers the tools
and the Gemini voices.

* **Keys** are kept in the database encrypted with AES-GCM under `PDF2EPUB_KEY_SECRET` (`web/keys.py`), bound to the
  user and provider; the browser only ever gets the last four characters back. A key is decrypted for a test the user
  asks for, and to hand it with that user's job to the worker that runs it.
* **The `ai` container** (`web/aiworker.py`) runs the jobs. It reaches the internet but has no access to the data
  volume; it calls the site's AI worker API (`web/aiapi.py`) with `PDF2EPUB_AI_TOKEN`, claims a job and gets that book,
  its paragraph cache and its owner's keys for the providers the job names. Each book runs in a child process that
  gets the keys over stdin and not the token. The new EPUB is uploaded and checked by the sandboxed conversion worker
  (the `finalize` action) before it can be downloaded. Three books at a time; they mostly wait for the providers.
* **Limits**: `PDF2EPUB_AI_JOBS_PER_DAY` (default 5) new jobs a day per user, plus the usual waiting-jobs and storage
  limits.

## Usage limits and continuing later

A short rate limit (up to 2 minutes) is waited out. A limit that lasts, such as a free tier's daily or monthly
quota, or a provider that stays down, stops the run once every provider in the job's list has given up, and the job
**pauses until the limit resets** instead of failing. The reset time is what the provider says (`Retry-After`,
`X-RateLimit-Reset`, Google's "retry in 4h45m" or `retryDelay`), else its usual rule (`reset` in the catalogue):
Google's day ends at midnight Pacific time, OpenRouter's at midnight UTC, Cohere's trial and Mistral's free plan
count by the month.

* With **"If a usage limit is reached, continue on its own when it resets"** (on by default in the dialog) the job
  waits in the queue (`resume_at`) and the card says when it continues, with **Try now** and **Don't continue on its
  own**.
* Without it the job stops, and the card suggests the reset time: **Continue at 09:05 tomorrow** schedules it,
  **Try again now** runs it at once.

Either way it continues from its cached paragraphs. Gemini's voices do the same: when the day's requests are used
up the voice worker hands the book back with the reset time, so it reads other people's books meanwhile.

## How the text is kept faithful

Paragraphs go to the model as plain text in groups, separated by blank lines; inline markup travels as numbered
markers (⟨1⟩) that must come back in place. Every answer is checked before it is used:

* **Translation**: each paragraph must be Hebrew, of a plausible length, keep most of the source's sentences and keep
  its markers. A paragraph that fails is retried on its own; one that still fails is kept (best attempt) and listed in
  the job's report as "to check". Quotation marks a model adds to a paragraph whose source has none are removed. The
  contents entries are put in Hebrew. If a paragraph's markers cannot be kept, it keeps its text and its link anchors
  but loses its inline formatting (counted in the report).
* **OCR correction**: each word change is judged on its own and kept only if it is a scanning fix: a split or joined
  word, a stray character or punctuation glitch, a letter misread as one it resembles (ד/ר, ה/ח/ת, ו/ז/ן/י, ב/כ, ם/ס,
  ט/מ, ע/צ, ג/נ, final and non-final forms) or one missing or doubled letter. Vowel marks, spelling style (adding or
  dropping י/ו), word endings and different words are refused, so the author's text is never rewritten. The report
  lists the accepted corrections.
* **Modernizing**: each rewritten paragraph must be Hebrew, between 0.6 and 1.5 times the original's length, keep at
  least most of its sentences (splitting long ones is fine), every number (footnote marks, years), its foreign words
  and its markers (footnote marks written as ¹ ² count as 1 2 and are put back as plain digits). A paragraph that
  fails is retried on its own. If it still fails, a rewrite that only lost its formatting markers (used as plain
  text, its link targets kept) or a number (often a footnote mark garbled by the scan) is used and listed "to check";
  otherwise the paragraph keeps its original text and is listed as kept unchanged.

A provider that stops answering for a while (timeouts, server errors; NVIDIA's free servers are sometimes overloaded
for an hour) is retried with growing pauses, about 17 minutes in all, before the job moves to the next provider or
stops with **Try again**; one answer may take up to 5 minutes (an hour for a local model).

Finished paragraphs are cached in the job's folder (`translate-cache.json` / `ocrfix-cache.json` /
`modernize-cache.json`): a job stopped by a restart continues by itself, and a job that failed (every provider out of
quota) continues with **Try again**.

Code: `src/pdf2epub/ai.py` (providers, key stores, limits, fallback), `src/pdf2epub/bookai.py` (the engine), the
`translate`, `ocrfix` and `modernize` actions in `web/worker.py` (the local app's own worker thread, so a long job
does not hold up conversions), `web/keys.py`, `web/aiapi.py` and `web/aiworker.py` (the public site), and
`jobs.pause_job` (waiting for a reset).
