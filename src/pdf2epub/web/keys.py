"""The users' own API keys on the public site (AI book tools and online audiobook voices).

A signed-in user pastes a key from a provider (Google AI Studio, Cohere, ...). It is kept in the database encrypted
with AES-GCM under PDF2EPUB_KEY_SECRET, which only the web container holds; the user id and provider are bound to
the ciphertext, so a key copied to another row does not decrypt. The browser only ever gets back the last four
characters. A key is decrypted for two things only: a test request the user asks for, and handing it, with a job
of the same user, to the worker that runs that job (the AI worker or the voice worker, each over its own token).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
from typing import Any

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ..ai import BY_ID, SERVER_PROVIDERS, KeyStore
from .db import Database

MAX_KEY_CHARS = 400


class KeyCipher:
    def __init__(self, secret: str):
        if len(secret) < 32:
            raise ValueError("PDF2EPUB_KEY_SECRET must be at least 32 characters")
        key = hmac.new(secret.encode(), b"pdf2epub user API keys v1", hashlib.sha256).digest()
        self._aead = AESGCM(key)

    def encrypt(self, user_id: str, provider: str, plain: str) -> str:
        nonce = os.urandom(12)
        sealed = self._aead.encrypt(nonce, plain.encode(), f"{user_id}/{provider}".encode())
        return "v1:" + base64.b64encode(nonce + sealed).decode()

    def decrypt(self, user_id: str, provider: str, token: str) -> str:
        if not token.startswith("v1:"):
            raise ValueError("unknown key format")
        raw = base64.b64decode(token[3:])
        return self._aead.decrypt(raw[:12], raw[12:], f"{user_id}/{provider}".encode()).decode()


def clean_key(key: str) -> str:
    key = (key or "").strip()
    if len(key) > MAX_KEY_CHARS or not key.isprintable() or any(c.isspace() for c in key):
        raise ValueError("That doesn't look like an API key: paste just the key, without spaces")
    if len(key) < 12:
        raise ValueError("That key is too short: copy the whole key")
    return key


class UserKeys(KeyStore):
    """One user's keys, for ai.ProviderChain and the settings dialog."""

    providers = SERVER_PROVIDERS

    def __init__(self, db: Database, cipher: KeyCipher, user_id: str):
        self.db, self.cipher, self.user_id = db, cipher, user_id

    def load(self, decrypt: bool = True) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for row in self.db.user_keys(self.user_id):
            if row["provider"] not in BY_ID:
                continue
            entry: dict[str, Any] = {"models": row["models"] or {}, "hint": row["hint"]}
            if decrypt and row["secret"]:
                try:
                    entry["key"] = self.cipher.decrypt(self.user_id, row["provider"], row["secret"])
                except Exception:  # noqa: BLE001 -- a changed secret: the key is gone, the user adds it again
                    entry["hint"] = ""
            out[row["provider"]] = entry
        return out

    def stored(self) -> dict[str, dict[str, Any]]:
        return self.load(decrypt=False)  # the settings dialog never needs the keys themselves

    def save(self, updates: dict[str, dict[str, Any]]) -> None:
        """{"google": {"key": "...", "models": {...}}}; "key": "" removes the key (and the provider's entry)."""
        for pid, values in updates.items():
            if pid not in self.providers or not isinstance(values, dict):
                continue
            fields: dict[str, Any] = {}
            if "key" in values:
                key = (values.get("key") or "").strip()
                if not key:
                    self.db.delete_user_key(self.user_id, pid)
                    continue
                key = clean_key(key)
                fields["secret"] = self.cipher.encrypt(self.user_id, pid, key)
                fields["hint"] = f"…{key[-4:]}"
            if "models" in values:
                fields["models"] = self.clean_models(pid, values.get("models") or {})
            if fields:
                self.db.save_user_key(self.user_id, pid, **fields)

    def keys_for(self, providers: list[str]) -> dict[str, dict[str, Any]]:
        """Decrypted keys and models for these providers, to hand to the worker running this user's job."""
        stored = self.load()
        return {pid: {"key": stored[pid]["key"], "models": stored[pid].get("models", {})}
                for pid in providers if pid in stored and stored[pid].get("key")}
