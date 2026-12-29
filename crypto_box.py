"""Symmetric encryption for stored third-party credentials.

Integration secrets (API keys, tokens, client secrets) are encrypted before they
reach the database and decrypted only when a sync or test call needs them. They
are never returned to the browser and never logged.

Key resolution, in order:
  1. CREDENTIAL_KEY in the environment -- a urlsafe-base64 Fernet key.
     Preferred: the operator holds it, and it can be rotated without touching
     the filesystem.
  2. A key file next to the database (DB directory / .credential_key). That
     path is a bind mount in production, so the key survives container
     rebuilds. Created with 0600 on first use.

Losing the key means stored secrets cannot be decrypted; they would have to be
re-entered. `health()` reports which source is in use so that is visible rather
than silent.
"""

import os
import threading

try:
    from cryptography.fernet import Fernet, InvalidToken
    CRYPTO_AVAILABLE = True
except ImportError:  # pragma: no cover - cryptography ships with azure-identity
    Fernet = None
    InvalidToken = Exception
    CRYPTO_AVAILABLE = False

_PREFIX = "enc:v1:"          # marks a value this module produced
_lock = threading.Lock()
_cached = {"key": None, "source": None}


def _key_file_path():
    db_path = os.getenv("DB_PATH") or "/app/data/azure_costs.db"
    return os.path.join(os.path.dirname(os.path.abspath(db_path)) or ".", ".credential_key")


def _load_key():
    if _cached["key"]:
        return _cached["key"]
    with _lock:
        if _cached["key"]:
            return _cached["key"]

        env_key = (os.getenv("CREDENTIAL_KEY") or "").strip()
        if env_key:
            _cached["key"], _cached["source"] = env_key.encode(), "env"
            return _cached["key"]

        path = _key_file_path()
        if os.path.exists(path):
            with open(path, "rb") as fh:
                key = fh.read().strip()
            if key:
                _cached["key"], _cached["source"] = key, "file"
                return key

        if not CRYPTO_AVAILABLE:
            raise RuntimeError("cryptography is not installed; cannot create a credential key")

        key = Fernet.generate_key()
        directory = os.path.dirname(path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        # Several workers can boot at once on a fresh install. Each writes its
        # own temp file, then link() publishes it only if no key exists yet, so
        # exactly one wins and the rest adopt it. A plain rename would let the
        # last writer replace a key another worker had already encrypted with.
        tmp = "%s.%d.tmp" % (path, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
        try:
            os.link(tmp, path)
        except FileExistsError:
            with open(path, "rb") as fh:
                key = fh.read().strip()
            if not key:
                raise RuntimeError("the credential key file is empty: %s" % path)
            _cached["key"], _cached["source"] = key, "file"
            return key
        finally:
            os.unlink(tmp)
        _cached["key"], _cached["source"] = key, "file(new)"
        print("[Crypto] Generated a new credential key at %s" % path)
        return key


def available():
    return CRYPTO_AVAILABLE


def is_encrypted(value):
    return isinstance(value, str) and value.startswith(_PREFIX)


def encrypt(plaintext):
    """Encrypt a string. Empty input stays empty; already-encrypted input is
    returned untouched so re-saving a record cannot double-encrypt it."""
    if plaintext is None or plaintext == "":
        return ""
    if is_encrypted(plaintext):
        return plaintext
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography is not installed; refusing to store a secret in plaintext")
    token = Fernet(_load_key()).encrypt(str(plaintext).encode("utf-8"))
    return _PREFIX + token.decode("ascii")


def decrypt(value):
    """Decrypt a value produced by encrypt(). A value without the marker is
    assumed to predate encryption and is returned as-is, so existing rows keep
    working until they are re-saved."""
    if value is None or value == "":
        return ""
    if not is_encrypted(value):
        return value
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("cryptography is not installed; cannot decrypt stored secrets")
    try:
        return Fernet(_load_key()).decrypt(value[len(_PREFIX):].encode("ascii")).decode("utf-8")
    except InvalidToken:
        # Wrong or rotated key. Say so without echoing the ciphertext.
        raise RuntimeError("stored credential could not be decrypted with the current key")


def encrypt_map(data, secret_keys):
    out = dict(data or {})
    for k in secret_keys:
        if out.get(k):
            out[k] = encrypt(out[k])
    return out


def decrypt_map(data, secret_keys):
    out = dict(data or {})
    for k in secret_keys:
        if out.get(k):
            try:
                out[k] = decrypt(out[k])
            except RuntimeError:
                out[k] = ""
    return out


def health():
    """Non-sensitive status for diagnostics -- never includes the key itself."""
    try:
        _load_key()
        return {"available": CRYPTO_AVAILABLE, "source": _cached["source"], "ok": True}
    except Exception as exc:
        return {"available": CRYPTO_AVAILABLE, "source": None, "ok": False, "error": str(exc)}
