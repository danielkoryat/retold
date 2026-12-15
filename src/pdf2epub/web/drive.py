"""Google Drive: the folder that holds the book library ("Kindle Books").

The local app signs in to Google with a "Desktop app" OAuth client of its own (data/drive-client.json, made in the
Google Cloud project "Book Library Sync"). Google sends the browser back to this app at
http://127.0.0.1:<port>/api/drive/callback; the refresh token is kept in data/drive-token.json. The scope is full
Drive access, because books you add to the folder from the Drive website or your phone must be visible too
(the narrower drive.file scope only sees files the app made itself).

Every file in Drive has an MD5 of its content, so the library can recognise a book on the Kindle as the same
book in Drive without downloading either.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode

import httpx

SCOPE = "https://www.googleapis.com/auth/drive"
API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"
EPUB_MIME = "application/epub+zip"


class DriveError(Exception):
    """Drive refused or failed; the message is meant for the user."""


class DriveNotConnected(DriveError):
    """Not signed in to Google Drive (or the permission was withdrawn)."""


@dataclass(frozen=True)
class DriveFile:
    id: str
    name: str
    md5: str
    size: int


class Drive:
    def __init__(self, data_dir: Path, transport: httpx.BaseTransport | None = None):
        self.client_path = data_dir / "drive-client.json"
        self.token_path = data_dir / "drive-token.json"
        self._http = httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), transport=transport, follow_redirects=True)
        self._lock = threading.Lock()
        self._pending: dict[str, tuple[str, str, float]] = {}  # OAuth state -> (PKCE verifier, redirect uri, created)

    # -- set-up and sign-in --------------------------------------------------------------------------------

    def client(self) -> dict | None:
        try:
            data = json.loads(self.client_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return data.get("installed") or data.get("web")

    @property
    def configured(self) -> bool:
        return self.client() is not None

    def _token(self) -> dict:
        try:
            return json.loads(self.token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _save_token(self, token: dict) -> None:
        tmp = self.token_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(token, indent=1), encoding="utf-8")
        tmp.replace(self.token_path)

    @property
    def connected(self) -> bool:
        return bool(self._token().get("refresh_token"))

    @property
    def account(self) -> str:
        return self._token().get("email", "")

    def auth_url(self, redirect_uri: str) -> str:
        client = self.client()
        if client is None:
            raise DriveError("Google Drive is not set up: data/drive-client.json is missing")
        state = secrets.token_urlsafe(24)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        now = time.time()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if now - v[2] < 900}
            self._pending[state] = (verifier, redirect_uri, now)
        query = {
            "client_id": client["client_id"], "redirect_uri": redirect_uri, "response_type": "code", "scope": SCOPE,
            "access_type": "offline", "prompt": "consent", "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        }
        return f"{client.get('auth_uri', 'https://accounts.google.com/o/oauth2/auth')}?{urlencode(query)}"

    def finish(self, code: str, state: str) -> None:
        with self._lock:
            pending = self._pending.pop(state, None)
        if pending is None:
            raise DriveError("The Google sign-in expired or did not start here. Please try again.")
        verifier, redirect_uri, _ = pending
        client = self.client()
        res = self._http.post(client.get("token_uri", "https://oauth2.googleapis.com/token"), data={
            "code": code, "client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
            "redirect_uri": redirect_uri, "grant_type": "authorization_code", "code_verifier": verifier,
        })
        if res.status_code != 200:
            raise DriveError(f"Google refused the sign-in: {res.text[:300]}")
        data = res.json()
        if not data.get("refresh_token"):
            raise DriveError("Google did not grant offline access. Please try again.")
        if SCOPE not in data.get("scope", "").split():
            raise DriveError("Access to Google Drive was not granted. Please tick the Drive permission and try again.")
        token = {"refresh_token": data["refresh_token"], "access_token": data["access_token"],
                 "expires": time.time() + int(data.get("expires_in", 3600)), "folder_id": ""}
        self._save_token(token)
        about = self.request("GET", f"{API}/about", params={"fields": "user(emailAddress)"}).json()
        token["email"] = about.get("user", {}).get("emailAddress", "")
        self._save_token(token)

    def disconnect(self) -> None:
        token = self._token()
        if token.get("refresh_token"):
            try:
                self._http.post("https://oauth2.googleapis.com/revoke", data={"token": token["refresh_token"]})
            except httpx.HTTPError:
                pass
        self.token_path.unlink(missing_ok=True)

    def _access_token(self, force: bool = False) -> str:
        with self._lock:
            token = self._token()
            if not token.get("refresh_token"):
                raise DriveNotConnected("Google Drive is not connected")
            if not force and token.get("access_token") and token.get("expires", 0) > time.time() + 60:
                return token["access_token"]
            client = self.client()
            if client is None:
                raise DriveNotConnected("Google Drive is not set up: data/drive-client.json is missing")
            try:
                res = self._http.post(client.get("token_uri", "https://oauth2.googleapis.com/token"), data={
                    "client_id": client["client_id"], "client_secret": client.get("client_secret", ""),
                    "refresh_token": token["refresh_token"], "grant_type": "refresh_token",
                })
            except httpx.HTTPError as exc:
                raise DriveError(f"Cannot reach Google: {exc}") from None
            if res.status_code in (400, 401) and "invalid_grant" in res.text:
                self.token_path.unlink(missing_ok=True)
                raise DriveNotConnected("Google Drive access was withdrawn or expired. Please connect again.")
            if res.status_code != 200:
                raise DriveError(f"Google refused to renew access ({res.status_code})")
            data = res.json()
            token["access_token"] = data["access_token"]
            token["expires"] = time.time() + int(data.get("expires_in", 3600))
            self._save_token(token)
            return token["access_token"]

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        """An authorised Drive request: renews the access token once on 401, retries rate limits and server errors."""
        renewed = False
        base_headers = kwargs.pop("headers", {})
        for attempt in range(5):
            headers = {**base_headers, "Authorization": f"Bearer {self._access_token(force=renewed)}"}
            try:
                res = self._http.request(method, url, headers=headers, **kwargs)
            except httpx.HTTPError as exc:
                if attempt == 4:
                    raise DriveError(f"Cannot reach Google Drive: {exc}") from None
                time.sleep(2 ** attempt)
                continue
            if res.status_code == 401 and not renewed:
                renewed = True
                continue
            if res.status_code in (429, 500, 502, 503, 504) or (res.status_code == 403 and "rateLimitExceeded" in res.text):
                time.sleep(2 ** attempt)
                continue
            if res.status_code >= 400:
                try:
                    message = res.json()["error"]["message"]
                except (ValueError, KeyError, TypeError):
                    message = res.text[:200]
                error = DriveError(f"Google Drive: {message} ({res.status_code})")
                error.status = res.status_code  # type: ignore[attr-defined]
                raise error
            return res
        raise DriveError("Google Drive is busy; please try again later")

    # -- the library folder --------------------------------------------------------------------------------

    def folder(self, name: str) -> str:
        """The id of the library folder in My Drive, made when it does not exist yet."""
        token = self._token()
        cached = token.get("folder_id")
        if cached and token.get("folder_name") == name:
            try:
                meta = self.request("GET", f"{API}/files/{cached}", params={"fields": "id,trashed"}).json()
                if not meta.get("trashed"):
                    return cached
            except DriveError as exc:
                if getattr(exc, "status", 0) != 404:
                    raise
        escaped = name.replace("\\", "\\\\").replace("'", "\\'")
        found = self.request("GET", f"{API}/files", params={
            "q": f"name = '{escaped}' and mimeType = '{FOLDER_MIME}' and 'root' in parents and trashed = false",
            "fields": "files(id,name)", "spaces": "drive",
        }).json().get("files", [])
        if found:
            folder_id = found[0]["id"]
        else:
            folder_id = self.request("POST", f"{API}/files", params={"fields": "id"},
                                     json={"name": name, "mimeType": FOLDER_MIME, "parents": ["root"]}).json()["id"]
        token = self._token()
        token["folder_id"], token["folder_name"] = folder_id, name
        self._save_token(token)
        return folder_id

    def listing(self, folder_id: str) -> list[DriveFile]:
        """The EPUB books in the folder (not in subfolders, not in the trash)."""
        files: list[DriveFile] = []
        page = ""
        while True:
            params = {"q": f"'{folder_id}' in parents and trashed = false", "pageSize": "1000",
                      "fields": "nextPageToken,files(id,name,mimeType,md5Checksum,size)", "spaces": "drive"}
            if page:
                params["pageToken"] = page
            data = self.request("GET", f"{API}/files", params=params).json()
            for f in data.get("files", []):
                if f.get("md5Checksum") and (f.get("mimeType") == EPUB_MIME or f["name"].lower().endswith(".epub")):
                    files.append(DriveFile(f["id"], f["name"], f["md5Checksum"], int(f.get("size") or 0)))
            page = data.get("nextPageToken", "")
            if not page:
                return files

    def download(self, file_id: str, dest: Path) -> None:
        token = self._access_token()
        with self._http.stream("GET", f"{API}/files/{file_id}", params={"alt": "media"},
                               headers={"Authorization": f"Bearer {token}"}) as res:
            if res.status_code != 200:
                raise DriveError(f"Downloading from Google Drive failed ({res.status_code})")
            with open(dest, "wb") as fh:
                for chunk in res.iter_bytes(1 << 20):
                    fh.write(chunk)

    def upload(self, src: Path, name: str, folder_id: str) -> DriveFile:
        """Upload a book (resumable upload, so large books work) and check Drive received it intact."""
        data = Path(src).read_bytes()
        start = self.request("POST", f"{UPLOAD_API}/files", params={"uploadType": "resumable", "fields": "id"},
                             headers={"X-Upload-Content-Type": EPUB_MIME, "X-Upload-Content-Length": str(len(data))},
                             json={"name": name, "parents": [folder_id], "mimeType": EPUB_MIME})
        location = start.headers.get("location")
        if not location:
            raise DriveError("Google Drive did not start the upload")
        separator = "&" if "?" in location else "?"
        res = self.request("PUT", f"{location}{separator}fields=id,name,md5Checksum,size", content=data,
                           headers={"Content-Type": EPUB_MIME})
        info = res.json()
        if not info.get("md5Checksum"):  # the upload's answer may leave it out: ask for it
            info = self.request("GET", f"{API}/files/{info['id']}", params={"fields": "id,name,md5Checksum,size"}).json()
        expected = hashlib.md5(data).hexdigest()  # noqa: S324 -- a checksum, as Drive reports it
        if info.get("md5Checksum") != expected:
            self.trash(info["id"])  # never leave a damaged copy behind (it would look like another book)
            raise DriveError(f"{name} arrived damaged in Google Drive")
        return DriveFile(info["id"], info["name"], info["md5Checksum"], int(info.get("size") or len(data)))

    def trash(self, file_id: str) -> None:
        """Move a book to Drive's trash (it can be restored from there for 30 days)."""
        try:
            self.request("PATCH", f"{API}/files/{file_id}", params={"fields": "id"}, json={"trashed": True})
        except DriveError as exc:
            if getattr(exc, "status", 0) != 404:
                raise
