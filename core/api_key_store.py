"""
Secure API key storage with Fernet encryption, OS keyring master key,
and SHA-256 integrity hashing.
"""

import base64
import hashlib
import json
import os
import sqlite3
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

DB_PATH = ".files/test.db"
SERVICE_NAME = "rustin_ai"
KEYRING_USERNAME = "master_key"
_CACHED_MASTER_KEY: Optional[bytes] = None
_KEY_CACHE: dict[tuple[str, str, str], list[str]] = {}
_SAVED_KEYS_CACHE = _KEY_CACHE


def clear_key_cache() -> None:
    _KEY_CACHE.clear()


def _get_or_create_master_key() -> bytes:
    """Retrieve master secret from OS keyring (with file fallback in sandboxed environments)."""
    global _CACHED_MASTER_KEY
    if _CACHED_MASTER_KEY is not None:
        return _CACHED_MASTER_KEY

    try:
        import keyring

        secret = keyring.get_password(SERVICE_NAME, KEYRING_USERNAME)
        if not secret:
            secret = base64.urlsafe_b64encode(os.urandom(32)).decode()
            keyring.set_password(SERVICE_NAME, KEYRING_USERNAME, secret)
        _CACHED_MASTER_KEY = secret.encode()
        return _CACHED_MASTER_KEY
    except Exception:
        fallback_path = Path(DB_PATH).resolve().parent / ".master_key"
        fallback_path.parent.mkdir(parents=True, exist_ok=True)
        if fallback_path.exists():
            _CACHED_MASTER_KEY = fallback_path.read_bytes().strip()
        else:
            _CACHED_MASTER_KEY = base64.urlsafe_b64encode(os.urandom(32))
            fallback_path.write_bytes(_CACHED_MASTER_KEY)
        return _CACHED_MASTER_KEY


def _derive_fernet_key(salt: bytes) -> bytes:
    """Derive a Fernet-compatible key from the master secret + salt."""
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100_000,
    )
    return base64.urlsafe_b64encode(kdf.derive(_get_or_create_master_key()))


def encrypt_api_key(plaintext: str) -> tuple[bytes, str]:
    salt = os.urandom(16)
    key = _derive_fernet_key(salt)
    ciphertext = Fernet(key).encrypt(plaintext.encode())
    blob = salt + ciphertext
    integrity_hash = hashlib.sha256(blob).hexdigest()
    return blob, integrity_hash


def decrypt_api_key(blob: bytes, expected_hash: str) -> Optional[str]:
    actual_hash = hashlib.sha256(blob).hexdigest()
    if actual_hash != expected_hash:
        return None

    salt = blob[:16]
    ciphertext = blob[16:]
    try:
        key = _derive_fernet_key(salt)
        return Fernet(key).decrypt(ciphertext).decode()
    except (InvalidToken, Exception):
        return None


def _get_conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    return sqlite3.connect(DB_PATH)


def save_api_keys(user_id: str, provider: str, keys: list[str]):
    cleaned = [k.strip() for k in (keys or []) if k and k.strip()]
    ck = (str(DB_PATH), user_id, provider)
    if _KEY_CACHE.get(ck) == cleaned:
        return

    conn = _get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "DELETE FROM user_api_keys WHERE user_id = ? AND provider = ?",
            (user_id, provider),
        )
        for slot, key_value in enumerate(cleaned, start=1):
            blob, key_hash = encrypt_api_key(key_value)
            cursor.execute(
                """INSERT OR REPLACE INTO user_api_keys
                   (user_id, provider, key_slot, encrypted_key, key_hash)
                   VALUES (?, ?, ?, ?, ?)""",
                (user_id, provider, slot, blob, key_hash),
            )
        conn.commit()
        _KEY_CACHE[ck] = list(cleaned)
    finally:
        conn.close()


def load_api_keys(user_id: str, provider: str) -> list[str]:
    ck = (str(DB_PATH), user_id, provider)
    if ck in _KEY_CACHE:
        return list(_KEY_CACHE[ck])

    conn = _get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """SELECT key_slot, encrypted_key, key_hash FROM user_api_keys
               WHERE user_id = ? AND provider = ?
               ORDER BY key_slot""",
            (user_id, provider),
        )
        rows = cursor.fetchall()
        keys = []
        for _slot, encrypted_key, key_hash in rows:
            plaintext = decrypt_api_key(encrypted_key, key_hash)
            keys.append(plaintext or "")
        _KEY_CACHE[ck] = list(keys)
        return keys
    finally:
        conn.close()


def save_provider_settings(user_id: str, provider: str, model_name: str, extra: dict = None):
    conn = _get_conn()
    cursor = conn.cursor()
    try:
        extra_json = json.dumps(extra or {})
        cursor.execute(
            "UPDATE user_provider_settings SET last_active = 0 WHERE user_id = ?",
            (user_id,),
        )
        cursor.execute(
            """INSERT OR REPLACE INTO user_provider_settings
               (user_id, provider, model_name, last_active, extra_json)
               VALUES (?, ?, ?, 1, ?)""",
            (user_id, provider, model_name, extra_json),
        )
        conn.commit()
    finally:
        conn.close()


def load_provider_settings(user_id: str, provider: str) -> dict:
    conn = _get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """SELECT model_name, extra_json FROM user_provider_settings
               WHERE user_id = ? AND provider = ?""",
            (user_id, provider),
        )
        row = cursor.fetchone()
        if row:
            extra = {}
            try:
                extra = json.loads(row[1]) if row[1] else {}
            except json.JSONDecodeError:
                pass
            return {"model_name": row[0], **extra}
        return {}
    finally:
        conn.close()


def load_last_provider(user_id: str) -> Optional[str]:
    conn = _get_conn()
    cursor = conn.cursor()
    try:
        cursor.execute(
            """SELECT provider FROM user_provider_settings
               WHERE user_id = ? AND last_active = 1""",
            (user_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


_PROVIDER_UI_TO_DB = {
    "Gemini": "gemini",
    "OpenRouter": "openrouter",
    "Groq": "groq",
    "Ollama (Local)": "ollama",
}
_PROVIDER_DB_TO_UI = {v: k for k, v in _PROVIDER_UI_TO_DB.items()}


def save_settings_dict(user_id: str, settings: dict) -> None:
    """Persist a Chainlit settings dictionary into user_api_keys and user_provider_settings."""
    if not isinstance(settings, dict):
        return

    ui_provider = settings.get("llm_provider", "Gemini")
    db_provider = _PROVIDER_UI_TO_DB.get(ui_provider, ui_provider.lower())

    if db_provider == "gemini" and any(
        k in settings for k in ("gemini_api_key", "gemini_api_key_2", "gemini_api_key_3", "gemini_api_key_4")
    ):
        save_api_keys(
            user_id,
            "gemini",
            [
                settings.get("gemini_api_key", ""),
                settings.get("gemini_api_key_2", ""),
                settings.get("gemini_api_key_3", ""),
                settings.get("gemini_api_key_4", ""),
            ],
        )
    elif db_provider == "openrouter" and any(
        k in settings
        for k in ("openrouter_api_key", "openrouter_api_key_2", "openrouter_api_key_3", "openrouter_api_key_4")
    ):
        save_api_keys(
            user_id,
            "openrouter",
            [
                settings.get("openrouter_api_key", ""),
                settings.get("openrouter_api_key_2", ""),
                settings.get("openrouter_api_key_3", ""),
                settings.get("openrouter_api_key_4", ""),
            ],
        )
    elif db_provider == "groq" and "groq_api_key" in settings:
        save_api_keys(user_id, "groq", [settings.get("groq_api_key", "")])

    extra = {}
    if "terminal_access" in settings:
        extra["terminal_access"] = bool(settings["terminal_access"])
    if "use_docker_sandbox" in settings:
        extra["use_docker_sandbox"] = bool(settings["use_docker_sandbox"])

    if db_provider == "gemini":
        model_name = settings.get("gemini_model", "gemini-3.5-flash")
        if "gemini_model_options" in settings:
            extra["gemini_model_options"] = settings["gemini_model_options"]
    elif db_provider == "openrouter":
        model_name = settings.get("openrouter_model_name", "anthropic/claude-3.5-sonnet")
    elif db_provider == "groq":
        model_name = settings.get("groq_model", "llama-3.3-70b-versatile")
    else:
        model_name = settings.get("ollama_model", "llama3.2:1b")
        extra["base_url"] = settings.get("ollama_base_url", "http://127.0.0.1:11434")
        extra["auto_start"] = settings.get("ollama_auto_start", True)

    save_provider_settings(user_id, db_provider, model_name, extra=extra)


def load_all_saved_settings(user_id: str) -> dict:
    """Hydrate a full settings dict from saved DB state."""
    settings = {}

    last_provider = load_last_provider(user_id)
    if last_provider:
        settings["llm_provider"] = _PROVIDER_DB_TO_UI.get(last_provider, last_provider)
        active_prov_settings = load_provider_settings(user_id, last_provider)
        if "terminal_access" in active_prov_settings:
            settings["terminal_access"] = bool(active_prov_settings["terminal_access"])
        if "use_docker_sandbox" in active_prov_settings:
            settings["use_docker_sandbox"] = bool(active_prov_settings["use_docker_sandbox"])

    gemini_keys = load_api_keys(user_id, "gemini")
    key_fields = ["gemini_api_key", "gemini_api_key_2", "gemini_api_key_3", "gemini_api_key_4"]
    for i, field in enumerate(key_fields):
        if i < len(gemini_keys) and gemini_keys[i]:
            settings[field] = gemini_keys[i]

    gemini_settings = load_provider_settings(user_id, "gemini")
    if gemini_settings.get("model_name"):
        settings["gemini_model"] = gemini_settings["model_name"]
    if gemini_settings.get("gemini_model_options"):
        settings["gemini_model_options"] = gemini_settings["gemini_model_options"]

    or_keys = load_api_keys(user_id, "openrouter")
    or_fields = ["openrouter_api_key", "openrouter_api_key_2", "openrouter_api_key_3", "openrouter_api_key_4"]
    for i, field in enumerate(or_fields):
        if i < len(or_keys) and or_keys[i]:
            settings[field] = or_keys[i]

    or_settings = load_provider_settings(user_id, "openrouter")
    if or_settings.get("model_name"):
        settings["openrouter_model_name"] = or_settings["model_name"]

    groq_keys = load_api_keys(user_id, "groq")
    if groq_keys and groq_keys[0]:
        settings["groq_api_key"] = groq_keys[0]

    groq_settings = load_provider_settings(user_id, "groq")
    if groq_settings.get("model_name"):
        settings["groq_model"] = groq_settings["model_name"]

    ollama_settings = load_provider_settings(user_id, "ollama")
    if ollama_settings.get("model_name"):
        settings["ollama_model"] = ollama_settings["model_name"]
    if "base_url" in ollama_settings:
        settings["ollama_base_url"] = ollama_settings["base_url"]
    if "auto_start" in ollama_settings:
        settings["ollama_auto_start"] = ollama_settings["auto_start"]

    return settings
