"""The Kindle, reached over SSH/SFTP: KOReader's SSH server on a jailbroken Kindle.

Nothing runs on the Kindle for this: each sync opens one SSH connection, lists the books folder over SFTP (BusyBox
`ls` turns Hebrew names into question marks when its output is not a terminal, SFTP does not), hashes only the
files it has not seen before with the Kindle's own `md5sum`, copies what changed and disconnects.

KOReader keeps a book's reading position, highlights and settings in a `<book>.sdr` folder next to the book, so a
book is never renamed here, and removing a book removes its `.sdr` too (after returning its metadata file, so the
caller can keep a copy). A new book is written as `<name>.part` and renamed when complete: KOReader never sees a
half-copied file.
"""

from __future__ import annotations

import posixpath
import re
import shlex
import socket
import stat
from dataclasses import dataclass
from pathlib import Path

CONNECT_TIMEOUT = 8
DONE_MARKER = "/tmp/library-sync-done"  # tells the wake-up plugin the sync is over (see kindle_plugin/)
PLUGIN_DIR = "/mnt/us/koreader/plugins/librarysync.koplugin"


class KindleError(Exception):
    """Something on the Kindle went wrong; the message is meant for the user."""


class KindleUnreachable(KindleError):
    """The Kindle does not answer: asleep, Wi-Fi off, or KOReader's SSH server not started."""


@dataclass(frozen=True)
class KindleConfig:
    host: str = ""
    port: int = 2222
    user: str = "root"
    key: str = ""
    folder: str = "/mnt/us/documents/KOreaderbooks"

    @property
    def configured(self) -> bool:
        return bool(self.host and self.key and self.folder)


@dataclass(frozen=True)
class KindleFile:
    name: str
    size: int
    mtime: int


def reachable(cfg: KindleConfig, timeout: float = 2.0) -> bool:
    """Whether the Kindle's SSH port answers (a cheap check, without signing in)."""
    if not cfg.configured:
        return False
    try:
        with socket.create_connection((cfg.host, cfg.port), timeout=timeout):
            return True
    except OSError:
        return False


def progress_of(metadata: str) -> float | None:
    """How far the book has been read (0..1), from KOReader's metadata.epub.lua."""
    match = re.search(r'\["percent_finished"\]\s*=\s*([0-9.eE+-]+)', metadata)
    if not match:
        return None
    try:
        return max(0.0, min(1.0, float(match.group(1))))
    except ValueError:
        return None


class Kindle:
    """One SSH connection to the Kindle; use it as a context manager."""

    def __init__(self, cfg: KindleConfig):
        self.cfg = cfg
        self._ssh = None
        self._sftp = None

    def __enter__(self) -> "Kindle":
        import paramiko

        if not self.cfg.configured:
            raise KindleError("The Kindle is not set up (address, key and folder)")
        ssh = paramiko.SSHClient()
        ssh.load_system_host_keys()  # the Kindle's host key, saved when you first connected with ssh
        ssh.set_missing_host_key_policy(paramiko.RejectPolicy())
        try:
            ssh.connect(self.cfg.host, port=self.cfg.port, username=self.cfg.user, key_filename=self.cfg.key,
                        look_for_keys=False, allow_agent=False, timeout=CONNECT_TIMEOUT,
                        banner_timeout=CONNECT_TIMEOUT, auth_timeout=CONNECT_TIMEOUT)
        except paramiko.SSHException as exc:
            ssh.close()
            if "not found in known_hosts" in str(exc):
                raise KindleError(f"The Kindle's host key is not known yet: connect once with "
                                  f"ssh -p {self.cfg.port} {self.cfg.user}@{self.cfg.host}") from None
            raise KindleUnreachable(f"The Kindle refused the connection: {exc}") from None
        except OSError:
            ssh.close()
            raise KindleUnreachable("The Kindle is not reachable. Wake it up and make sure KOReader's SSH server is on.") from None
        self._ssh = ssh
        self._sftp = ssh.open_sftp()
        return self

    def __exit__(self, *exc) -> None:
        for closable in (self._sftp, self._ssh):
            try:
                if closable is not None:
                    closable.close()
            except Exception:  # noqa: BLE001 -- closing a dead connection
                pass
        self._sftp = self._ssh = None

    # -- helpers -------------------------------------------------------------------------------------------

    def path(self, name: str) -> str:
        if "/" in name or name in ("", ".", ".."):
            raise KindleError(f"Bad file name: {name!r}")
        return posixpath.join(self.cfg.folder, name)

    def run(self, command: str, timeout: float = 60) -> str:
        _stdin, stdout, stderr = self._ssh.exec_command(command, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        status = stdout.channel.recv_exit_status()
        if status != 0:
            raise KindleError(f"Command failed on the Kindle ({status}): {stderr.read().decode('utf-8', 'replace').strip()}")
        return out

    # -- books ---------------------------------------------------------------------------------------------

    def listing(self) -> list[KindleFile]:
        """The EPUB files in the books folder (not in subfolders)."""
        try:
            entries = self._sftp.listdir_attr(self.cfg.folder)
        except OSError:
            raise KindleError(f"The books folder {self.cfg.folder} is missing on the Kindle") from None
        return [
            KindleFile(e.filename, int(e.st_size or 0), int(e.st_mtime or 0))
            for e in entries
            if stat.S_ISREG(e.st_mode or 0) and e.filename.lower().endswith(".epub") and not e.filename.startswith(".")
        ]

    def md5(self, names: list[str]) -> dict[str, str]:
        """MD5 of each file, computed on the Kindle (a few milliseconds a book; nothing is downloaded)."""
        out: dict[str, str] = {}
        for start in range(0, len(names), 25):
            batch = names[start:start + 25]
            command = "; ".join(f"md5sum < {shlex.quote(self.path(n))} 2>/dev/null || echo ERR" for n in batch)
            lines = self.run(command).splitlines()
            if len(lines) != len(batch):
                raise KindleError("Unexpected answer from md5sum on the Kindle")
            for name, line in zip(batch, lines):
                digest = line.split()[0] if line.strip() else ""
                if re.fullmatch(r"[0-9a-f]{32}", digest):
                    out[name] = digest
        return out

    def download(self, name: str, dest: Path) -> None:
        self._sftp.get(self.path(name), str(dest))

    def upload(self, src: Path, name: str) -> int:
        """Write a new book: to <name>.part first, renamed once complete and the right size. Returns the file's
        modification time on the Kindle."""
        target = self.path(name)
        part = target + ".part"
        size = Path(src).stat().st_size
        try:
            self._sftp.stat(target)
            raise KindleError(f"{name} already exists on the Kindle")
        except FileNotFoundError:
            pass
        try:
            self._sftp.put(str(src), part, confirm=True)
            if self._sftp.stat(part).st_size != size:
                raise KindleError(f"Copying {name} to the Kindle was incomplete")
            self._sftp.rename(part, target)
        except Exception:
            try:
                self._sftp.remove(part)
            except OSError:
                pass
            raise
        return int(self._sftp.stat(target).st_mtime or 0)

    def remove(self, name: str) -> bytes | None:
        """Delete a book and its KOReader .sdr folder. Returns the .sdr's metadata file (reading position and
        highlights), so it can be kept."""
        target = self.path(name)
        sdr = posixpath.splitext(target)[0] + ".sdr"
        saved = None
        try:
            entries = self._sftp.listdir_attr(sdr)
        except OSError:
            entries = []
        for entry in entries:
            child = posixpath.join(sdr, entry.filename)
            if entry.filename.startswith("metadata.") and entry.filename.endswith(".lua") and saved is None:
                with self._sftp.open(child, "rb") as fh:
                    saved = fh.read()
            if stat.S_ISDIR(entry.st_mode or 0):
                continue  # KOReader keeps no folders in .sdr; never recurse into something unexpected
            self._sftp.remove(child)
        if entries:
            try:
                self._sftp.rmdir(sdr)
            except OSError:
                pass
        try:
            self._sftp.remove(target)
        except FileNotFoundError:
            pass
        return saved

    def progress(self, names: list[str]) -> dict[str, float]:
        """How far each book has been read, from its .sdr folder (books never opened have none)."""
        try:
            sdrs = {e.filename for e in self._sftp.listdir_attr(self.cfg.folder) if stat.S_ISDIR(e.st_mode or 0)}
        except OSError:
            return {}
        out = {}
        for name in names:
            sdr = posixpath.splitext(name)[0] + ".sdr"
            if sdr not in sdrs:
                continue
            try:
                with self._sftp.open(posixpath.join(self.cfg.folder, sdr, "metadata.epub.lua"), "rb") as fh:
                    value = progress_of(fh.read(200_000).decode("utf-8", "replace"))
            except OSError:
                continue
            if value is not None:
                out[name] = value
        return out

    def free_name(self, name: str, taken: set[str]) -> str:
        """name, or "name (2).epub" etc. when a different book already has it."""
        stem, ext = posixpath.splitext(name)
        candidate, n = name, 2
        lowered = {t.lower() for t in taken}
        while candidate.lower() in lowered:
            candidate = f"{stem} ({n}){ext}"
            n += 1
        return candidate

    # -- the wake-up plugin --------------------------------------------------------------------------------

    def mark_done(self) -> None:
        self.run(f"touch {DONE_MARKER}")

    def plugin_version(self) -> str:
        try:
            with self._sftp.open(f"{PLUGIN_DIR}/version.txt", "rb") as fh:
                return fh.read(100).decode("utf-8", "replace").strip()
        except OSError:
            return ""

    def install_plugin(self, files: dict[str, bytes]) -> None:
        """Copy the plugin's files (name -> content) into KOReader's plugins folder; KOReader loads it on its
        next start."""
        try:
            self._sftp.mkdir(PLUGIN_DIR)
        except OSError:
            pass
        for name, data in files.items():
            with self._sftp.open(f"{PLUGIN_DIR}/{name}.part", "wb") as fh:
                fh.write(data)
            try:
                self._sftp.remove(f"{PLUGIN_DIR}/{name}")
            except OSError:
                pass
            self._sftp.rename(f"{PLUGIN_DIR}/{name}.part", f"{PLUGIN_DIR}/{name}")

    def remove_plugin(self) -> None:
        try:
            for name in self._sftp.listdir(PLUGIN_DIR):
                self._sftp.remove(f"{PLUGIN_DIR}/{name}")
            self._sftp.rmdir(PLUGIN_DIR)
        except OSError:
            pass
