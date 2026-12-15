# Book library: Google Drive and the Kindle

The local app's **Library** tab shows every EPUB in a Google Drive folder (**Kindle Books** by default) with its cover,
title, author and reading progress, and keeps that folder in step with the KOReader books folder on a jailbroken
Kindle. Google Drive holds the master copy.

## How it stays in step

Books are recognised by the MD5 of their content (Drive reports it; the Kindle computes it with `md5sum`), so a book is
never uploaded twice, even under another name.

| What happens | Result |
|---|---|
| A book only on the Kindle (copied there by hand) | Uploaded to Drive |
| A book only in Drive (added on the Drive website or phone, or with **Add EPUB**) | Copied to the Kindle |
| **Delete from library** in the app | Moved to Drive's trash, deleted from the Kindle (when the Kindle is asleep, as soon as it next connects) |
| Deleted in Drive | Deleted from the Kindle |
| Deleted on the Kindle | Moved to Drive's trash and removed from the library |
| **Remove from Kindle** in the app | Off the Kindle only; the book stays in the library |
| An exact copy of a book already in Drive | The copy goes to Drive's trash |

Drive's trash keeps deleted books for 30 days. When a book is deleted from the Kindle, its KOReader reading position and
highlights (`<book>.sdr/metadata.epub.lua`) are kept in `data/library/removed/`.

**Safety brake:** when a sync would delete more than 3 books, or more than a quarter of the library, in one go (a moved
Drive folder, the Kindle's storage not mounted), nothing is deleted; the library page lists the books and asks you to
confirm. An empty Kindle books folder stops the sync the same way.

## When it syncs

* **Sync now**, and right after you add, delete, or send/remove a book;
* while the app runs: as soon as the Kindle wakes up and answers, every 15 minutes while it stays awake, and every
  15 minutes for Drive alone while it sleeps;
* **while the Kindle sleeps:** a KOReader plugin (`librarysync.koplugin`, installed by the first sync) wakes it every
  3 hours by default without touching the screen, turns Wi-Fi on and keeps it awake for up to 3 minutes. The app (it
  checks every 30 seconds) syncs, leaves `/tmp/library-sync-done`, and the Kindle goes back to sleep. Each wake-up
  costs a little battery; change the interval or turn it off (Never) in **Settings**. The plugin starts after KOReader
  restarts, and logs every wake-up to `/mnt/us/koreader/librarysync.log`. The computer has to be on with the app
  running for a wake-up to sync.

Nothing else is installed on the Kindle: a sync is one SSH connection that lists the folder over SFTP, hashes only new
or changed files, copies what changed (written as `<name>.part`, renamed when complete) and disconnects.

From a terminal: `uv run pdf2epub-sync --dry-run` shows what a sync would do; `uv run pdf2epub-sync` does it.

## Setting it up

1. **Kindle:** KOReader's SSH server on (KOReader menu → Network → SSH server, with "Login without password" and your
   public key in KOReader's `settings/SSH/authorized_keys`). Connect once with
   `ssh -i <key> -p 2222 root@<kindle address>` so the Kindle's host key is in `~/.ssh/known_hosts`.
2. **Google:** a Google Cloud project with the Drive API on, an OAuth consent screen (External, **In production**:
   in Testing, Google expires the sign-in every 7 days) and a **Desktop app** OAuth client. Its JSON goes to
   `data/drive-client.json`. (This was done for the project "Book Library Sync".)
3. In the app: **Library → Connect Google Drive** (Google warns that the app is unverified: Advanced → Go to Book
   Library), then **Settings** for the Kindle's address, key file and books folder.

Settings are stored in `data/library.json`, the Drive sign-in in `data/drive-token.json`, the library in the `books`
table of `data/pdf2epub.db`, cover thumbnails in `data/library/covers/`. All of `data/` stays out of git.

## When something is wrong

* **Kindle: asleep or out of reach** — wake it; KOReader's SSH server must be running (Settings in KOReader can
  start it automatically).
* **"The Kindle's host key is not known yet"** — connect once with `ssh` (step 1).
* **"Google Drive access was withdrawn or expired"** — Connect Google Drive again (Settings → Disconnect first, if
  needed).
* **The wake-up plugin did nothing** — check `/mnt/us/koreader/librarysync.log` on the Kindle, and that KOReader was
  restarted after the plugin was installed (it shows as "Library sync wake-up" in KOReader's plugin list).

Code: `web/shelfplan.py` (what a sync should do: a pure function, see its docstring for the rules), `web/shelf.py`
(carrying it out, the background loop, the API), `web/drive.py`, `web/kindle.py`, `web/kindle_plugin/`.
