"""Load optional online-voice keys (Deepdub, Gemini) without placing them in the project or job records: from an
environment variable, or on Windows from a generic credential in Windows Credential Manager."""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

CREDENTIAL_TARGET = "pdf2epub/deepdub"


def api_key() -> str:
    return credential(CREDENTIAL_TARGET, "DEEPDUB_API_KEY")


def credential(target: str, env: str) -> str:
    """The key in the environment variable env, else the generic Windows credential target, else ""."""
    key = os.environ.get(env, "").strip()
    if key:
        return key
    if os.name != "nt":
        return ""

    class Credential(ctypes.Structure):
        _fields_ = [("Flags", wintypes.DWORD), ("Type", wintypes.DWORD), ("TargetName", wintypes.LPWSTR),
                    ("Comment", wintypes.LPWSTR), ("LastWritten", wintypes.FILETIME),
                    ("CredentialBlobSize", wintypes.DWORD), ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                    ("Persist", wintypes.DWORD), ("AttributeCount", wintypes.DWORD), ("Attributes", ctypes.c_void_p),
                    ("TargetAlias", wintypes.LPWSTR), ("UserName", wintypes.LPWSTR)]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi.CredReadW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(ctypes.POINTER(Credential))]
    advapi.CredReadW.restype = wintypes.BOOL
    advapi.CredFree.argtypes = [ctypes.c_void_p]
    found = ctypes.POINTER(Credential)()
    if not advapi.CredReadW(target, 1, 0, ctypes.byref(found)):
        return ""
    try:
        blob = ctypes.string_at(found.contents.CredentialBlob, found.contents.CredentialBlobSize)
        return blob.decode("utf-16-le").rstrip("\0").strip()
    finally:
        advapi.CredFree(found)
