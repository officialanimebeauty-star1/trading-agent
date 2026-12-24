"""Encrypted at-rest storage for the browser session (cookies + storage state).

ARCHITECTURE.md B1: the session (cookies / localStorage) of the persistent
browser profile is encrypted at rest, with its key beside the other secrets,
outside the repository. The account password is never stored, never accepted
by this API and never typed by the system.

Primitives (documented honestly)
--------------------------------
Preferred backend, when ``cryptography`` is importable: a sealed-box style
construction - every save generates an ephemeral X25519 key pair, runs ECDH
with the recipient's static X25519 public key, derives a 256-bit key with
HKDF-SHA256 and encrypts with ChaCha20-Poly1305. The blob is
``ephemeral_public(32) || nonce(12) || ciphertext+tag``; the header and the
caller's associated data are authenticated. This is the same shape as
libsodium's ``crypto_box_seal`` (anonymous sender, authenticated recipient)
but is NOT byte-compatible with it.

Fallback backend when ``cryptography`` is missing: a stdlib-only authenticated
encryption built from ``hashlib``/``hmac``: HKDF-SHA256 derives an encryption
key and a MAC key; the keystream is ``HMAC-SHA256(enc_key, nonce || counter)``
in counter mode (XORed with the plaintext); the tag is
``HMAC-SHA256(mac_key, aad || nonce || ciphertext)`` (encrypt-then-MAC,
verified in constant time before decrypting). Python's stdlib has no AES, so
this fallback is NOT AES-GCM; it is the HMAC-based AEAD described here and
the envelope records which algorithm produced it.

Envelope on disk: JSON ``{"v": 1, "alg": <alg id>, "blob": <base64>}`` written
with mode 0600 via a temp file + ``os.replace``. No plaintext is ever written.

Key material: 32 random bytes from ``OLAMYAD_SESSION_KEY_FILE`` (path to a
0600 file) or ``OLAMYAD_SESSION_KEY`` (base64url or hex), or passed explicitly.
Key files inside the repository are refused.

Session state schema: only ``{"cookies": [...], "origins": [...]}`` (the
Playwright storage-state shape). Unknown top-level fields and credential-like
fields (names containing password/passwd/pwd/passphrase, card numbers) are
rejected, not silently dropped.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

ENV_KEY_FILE = "OLAMYAD_SESSION_KEY_FILE"
ENV_KEY = "OLAMYAD_SESSION_KEY"

KEY_BYTES = 32
ENVELOPE_VERSION = 1

ALG_SEALED_BOX = "x25519-hkdf-sha256-chacha20poly1305"
ALG_HMAC = "hkdf-sha256-hmac-sha256-ctr-etm"

ALLOWED_STATE_KEYS = frozenset({"cookies", "origins"})
ALLOWED_COOKIE_KEYS = frozenset(
    {
        "name",
        "value",
        "domain",
        "path",
        "expires",
        "httpOnly",
        "secure",
        "sameSite",
        "url",
        "partitionKey",
        "size",
        "session",
    }
)
ALLOWED_ORIGIN_KEYS = frozenset({"origin", "localStorage"})
ALLOWED_LOCAL_STORAGE_KEYS = frozenset({"name", "value"})
FORBIDDEN_FIELD_TOKENS = (
    "password",
    "passwd",
    "pwd",
    "passphrase",
    "card_number",
    "cardnumber",
    "cvv",
    "cvc",
    "pin_code",
    "security_answer",
)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class SessionStoreError(Exception):
    """Base class for session storage failures."""


class SessionKeyError(SessionStoreError):
    """Missing, malformed or unsafe session key configuration."""


class SessionTamperedError(SessionStoreError):
    """The stored envelope failed authentication or was structurally invalid."""


class SessionStateError(SessionStoreError):
    """The session state passed to the store is not an allowed shape."""


# ---------------------------------------------------------------------------
# Key handling
# ---------------------------------------------------------------------------


def repo_root() -> Path:
    """Repository root of the trading-agent checkout (contains pyproject.toml)."""
    return Path(__file__).resolve().parents[3]


def is_inside(path: str | os.PathLike[str], root: str | os.PathLike[str] | None = None) -> bool:
    """True when ``path`` resolves inside ``root`` (default: the repo root)."""
    base = Path(root).resolve() if root is not None else repo_root()
    target = Path(path).expanduser().resolve()
    try:
        target.relative_to(base)
        return True
    except ValueError:
        return False


def ensure_key_path_outside_repo(
    path: str | os.PathLike[str], *, root: str | os.PathLike[str] | None = None
) -> Path:
    resolved = Path(path).expanduser().resolve()
    if is_inside(resolved, root):
        raise SessionKeyError(
            f"session key file must live outside the repository, refusing path: {resolved}"
        )
    return resolved


def generate_key() -> bytes:
    """Fresh 32-byte session key."""
    return os.urandom(KEY_BYTES)


def encode_key(key: bytes) -> str:
    """Base64url (unpadded) text form of a key."""
    return base64.urlsafe_b64encode(key).decode("ascii").rstrip("=")


def decode_key(text: str) -> bytes:
    """Decode a key from base64url/base64 or hex; must be exactly 32 bytes."""
    raw = text.strip()
    if not raw:
        raise SessionKeyError("session key is empty")
    candidates: list[bytes] = []
    try:
        padded = raw + "=" * (-len(raw) % 4)
        candidates.append(base64.urlsafe_b64decode(padded.encode("ascii")))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        pass
    try:
        candidates.append(base64.b64decode(raw.encode("ascii"), validate=True))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        pass
    try:
        candidates.append(bytes.fromhex(raw))
    except ValueError:
        pass
    for candidate in candidates:
        if len(candidate) == KEY_BYTES:
            return candidate
    raise SessionKeyError(
        f"session key must decode to exactly {KEY_BYTES} bytes (base64url or hex)"
    )


def load_key_file(path: str | os.PathLike[str], *, root: str | os.PathLike[str] | None = None) -> bytes:
    resolved = ensure_key_path_outside_repo(path, root=root)
    try:
        text = resolved.read_text(encoding="utf-8")
    except OSError as exc:
        raise SessionKeyError(f"cannot read session key file {resolved}: {exc}") from exc
    key = decode_key(text)
    mode = resolved.stat().st_mode & 0o777
    if os.name == "posix" and mode & 0o077:
        raise SessionKeyError(
            f"session key file {resolved} has permissions {oct(mode)}; tighten it to 0600"
        )
    return key


def write_key_file(
    path: str | os.PathLike[str],
    key: bytes | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
) -> Path:
    """Create a new 0600 key file outside the repo. Refuses to overwrite."""
    resolved = ensure_key_path_outside_repo(path, root=root)
    material = key if key is not None else generate_key()
    if len(material) != KEY_BYTES:
        raise SessionKeyError(f"session key must be {KEY_BYTES} bytes")
    resolved.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(resolved, flags, 0o600)
    try:
        os.write(fd, encode_key(material).encode("ascii") + b"\n")
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name == "posix":
        os.chmod(resolved, 0o600)
    return resolved


def load_or_create_key_file(
    path: str | os.PathLike[str], *, root: str | os.PathLike[str] | None = None
) -> bytes:
    resolved = ensure_key_path_outside_repo(path, root=root)
    if resolved.exists():
        return load_key_file(resolved, root=root)
    write_key_file(resolved, root=root)
    return load_key_file(resolved, root=root)


def load_key_from_env(
    env: Mapping[str, str] | None = None, *, root: str | os.PathLike[str] | None = None
) -> bytes:
    """Load the session key from OLAMYAD_SESSION_KEY_FILE or OLAMYAD_SESSION_KEY."""
    source = os.environ if env is None else env
    key_file = source.get(ENV_KEY_FILE)
    if key_file:
        return load_or_create_key_file(key_file, root=root)
    key_text = source.get(ENV_KEY)
    if key_text:
        return decode_key(key_text)
    raise SessionKeyError(
        f"no session key configured: set {ENV_KEY_FILE} (a path outside the repo) "
        f"or {ENV_KEY} (32 bytes, base64url or hex)"
    )


# ---------------------------------------------------------------------------
# Stdlib helpers for the fallback AEAD
# ---------------------------------------------------------------------------


def _hkdf_sha256(key: bytes, *, info: bytes, length: int, salt: bytes = b"") -> bytes:
    """RFC 5869 HKDF with HMAC-SHA256 (stdlib only)."""
    actual_salt = salt or b"\x00" * hashlib.sha256().digest_size
    prk = hmac.new(actual_salt, key, hashlib.sha256).digest()
    output = b""
    block = b""
    counter = 1
    while len(output) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        output += block
        counter += 1
    return output[:length]


def _xor_bytes(left: bytes, right: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(left, right))


# ---------------------------------------------------------------------------
# Ciphers
# ---------------------------------------------------------------------------


class SessionCipher(Protocol):
    alg: str

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes: ...

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes: ...


def cryptography_available() -> bool:
    try:
        import cryptography  # noqa: F401
    except Exception:
        return False
    return True


class SealedBoxCipher:
    """Sealed-box shape: ephemeral X25519 ECDH + HKDF-SHA256 + ChaCha20-Poly1305."""

    alg = ALG_SEALED_BOX

    def __init__(self, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise SessionKeyError(f"session key must be {KEY_BYTES} bytes")
        try:
            from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        except Exception as exc:  # pragma: no cover - depends on environment
            raise SessionKeyError(
                "the sealed-box backend needs the 'cryptography' package"
            ) from exc
        self._key_bytes = bytes(key)
        self._private = X25519PrivateKey.from_private_bytes(self._key_bytes)
        self._public = self._private.public_key()

    def _derive(self, shared: bytes) -> bytes:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        return HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=b"olamyad-browser-session-v1",
        ).derive(shared)

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes:
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

        ephemeral = X25519PrivateKey.generate()
        ephemeral_public = ephemeral.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        shared = ephemeral.exchange(self._public)
        key = self._derive(shared)
        nonce = os.urandom(12)
        ciphertext = ChaCha20Poly1305(key).encrypt(nonce, plaintext, aad + ephemeral_public)
        return ephemeral_public + nonce + ciphertext

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PublicKey
        from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

        if len(blob) < 32 + 12 + 16:
            raise SessionTamperedError("sealed session blob is too short")
        ephemeral_public, nonce, ciphertext = blob[:32], blob[32:44], blob[44:]
        try:
            peer = X25519PublicKey.from_public_bytes(ephemeral_public)
            shared = self._private.exchange(peer)
            key = self._derive(shared)
            return ChaCha20Poly1305(key).decrypt(nonce, ciphertext, aad + ephemeral_public)
        except InvalidTag as exc:
            raise SessionTamperedError("session authentication failed (tampered or wrong key)") from exc
        except SessionTamperedError:
            raise
        except Exception as exc:
            raise SessionTamperedError(f"session could not be decrypted: {exc}") from exc


class HmacAeadCipher:
    """Stdlib fallback AEAD: HMAC-SHA256 counter keystream + HMAC-SHA256 tag.

    Not AES-GCM (the stdlib has no AES). Encrypt-then-MAC with constant-time
    tag verification before any decryption.
    """

    alg = ALG_HMAC
    _NONCE_BYTES = 16
    _TAG_BYTES = 32
    _MAX_PLAINTEXT = 1 << 20

    def __init__(self, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise SessionKeyError(f"session key must be {KEY_BYTES} bytes")
        self._enc_key = _hkdf_sha256(key, info=b"olamyad-session-enc-v1", length=32)
        self._mac_key = _hkdf_sha256(key, info=b"olamyad-session-mac-v1", length=32)

    def _keystream(self, nonce: bytes, length: int) -> bytes:
        blocks = []
        counter = 0
        produced = 0
        while produced < length:
            block = hmac.new(
                self._enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256
            ).digest()
            blocks.append(block)
            produced += len(block)
            counter += 1
        return b"".join(blocks)[:length]

    def _tag(self, aad: bytes, nonce: bytes, ciphertext: bytes) -> bytes:
        mac = hmac.new(self._mac_key, digestmod=hashlib.sha256)
        mac.update(len(aad).to_bytes(4, "big"))
        mac.update(aad)
        mac.update(nonce)
        mac.update(ciphertext)
        return mac.digest()

    def encrypt(self, plaintext: bytes, aad: bytes = b"") -> bytes:
        if len(plaintext) > self._MAX_PLAINTEXT:
            raise SessionStoreError("session payload too large")
        nonce = os.urandom(self._NONCE_BYTES)
        ciphertext = _xor_bytes(plaintext, self._keystream(nonce, len(plaintext)))
        tag = self._tag(aad, nonce, ciphertext)
        return nonce + ciphertext + tag

    def decrypt(self, blob: bytes, aad: bytes = b"") -> bytes:
        minimum = self._NONCE_BYTES + self._TAG_BYTES
        if len(blob) < minimum:
            raise SessionTamperedError("session blob is too short")
        nonce = blob[: self._NONCE_BYTES]
        ciphertext = blob[self._NONCE_BYTES : -self._TAG_BYTES]
        tag = blob[-self._TAG_BYTES :]
        expected = self._tag(aad, nonce, ciphertext)
        if not hmac.compare_digest(tag, expected):
            raise SessionTamperedError("session authentication failed (tampered or wrong key)")
        return _xor_bytes(ciphertext, self._keystream(nonce, len(ciphertext)))


def make_cipher(key: bytes, *, prefer_cryptography: bool = True) -> SessionCipher:
    """Pick the strongest available backend for a 32-byte key."""
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise SessionKeyError(f"session key must be {KEY_BYTES} bytes")
    if prefer_cryptography and cryptography_available():
        return SealedBoxCipher(bytes(key))
    return HmacAeadCipher(bytes(key))


def cipher_for_alg(alg: str, key: bytes) -> SessionCipher:
    """Rebuild the exact backend recorded in an envelope."""
    if alg == ALG_SEALED_BOX:
        return SealedBoxCipher(bytes(key))
    if alg == ALG_HMAC:
        return HmacAeadCipher(bytes(key))
    raise SessionTamperedError(f"unknown session encryption algorithm: {alg!r}")


def default_alg() -> str:
    return ALG_SEALED_BOX if cryptography_available() else ALG_HMAC


# ---------------------------------------------------------------------------
# Session state validation
# ---------------------------------------------------------------------------


def _contains_forbidden_token(value: str) -> str | None:
    lowered = value.lower()
    for token in FORBIDDEN_FIELD_TOKENS:
        if token in lowered:
            return token
    return None


def _check_name(name: Any, where: str) -> str:
    if not isinstance(name, str) or not name:
        raise SessionStateError(f"{where}: name must be a non-empty string")
    token = _contains_forbidden_token(name)
    if token is not None:
        raise SessionStateError(
            f"{where}: field {name!r} looks like a credential ({token}); "
            "the session store only accepts cookies and origin storage"
        )
    return name


def validate_session_state(state: Any) -> dict[str, Any]:
    """Validate and normalize a Playwright-shaped storage state.

    Only cookies and origin localStorage are accepted. Anything else - in
    particular any credential-like field - raises :class:`SessionStateError`.
    """
    if not isinstance(state, Mapping):
        raise SessionStateError("session state must be a mapping with 'cookies' and/or 'origins'")
    unknown = sorted(set(state) - ALLOWED_STATE_KEYS)
    if unknown:
        raise SessionStateError(
            f"unsupported session state fields: {unknown}; only 'cookies' and 'origins' are kept"
        )

    cookies_in = state.get("cookies", [])
    if not isinstance(cookies_in, Sequence) or isinstance(cookies_in, (str, bytes)):
        raise SessionStateError("session state 'cookies' must be a list")
    cookies: list[dict[str, Any]] = []
    for index, cookie in enumerate(cookies_in):
        if not isinstance(cookie, Mapping):
            raise SessionStateError(f"cookie[{index}] must be a mapping")
        extra = sorted(set(cookie) - ALLOWED_COOKIE_KEYS)
        if extra:
            raise SessionStateError(f"cookie[{index}] has unsupported fields: {extra}")
        _check_name(cookie.get("name"), f"cookie[{index}]")
        value = cookie.get("value", "")
        if not isinstance(value, str):
            raise SessionStateError(f"cookie[{index}] value must be a string")
        cleaned: dict[str, Any] = {"name": cookie["name"], "value": value}
        for key in ("domain", "path", "url", "sameSite"):
            if key in cookie and cookie[key] is not None:
                if not isinstance(cookie[key], str):
                    raise SessionStateError(f"cookie[{index}].{key} must be a string")
                cleaned[key] = cookie[key]
        for key in ("expires", "size"):
            if key in cookie and cookie[key] is not None:
                if isinstance(cookie[key], bool) or not isinstance(cookie[key], (int, float)):
                    raise SessionStateError(f"cookie[{index}].{key} must be a number")
                cleaned[key] = cookie[key]
        for key in ("httpOnly", "secure", "session"):
            if key in cookie and cookie[key] is not None:
                if not isinstance(cookie[key], bool):
                    raise SessionStateError(f"cookie[{index}].{key} must be a boolean")
                cleaned[key] = cookie[key]
        if "partitionKey" in cookie and cookie["partitionKey"] is not None:
            if not isinstance(cookie["partitionKey"], Mapping):
                raise SessionStateError(f"cookie[{index}].partitionKey must be a mapping")
            cleaned["partitionKey"] = json.loads(json.dumps(dict(cookie["partitionKey"])))
        if not cleaned.get("domain") and not cleaned.get("url"):
            raise SessionStateError(f"cookie[{index}] needs a 'domain' or 'url'")
        cookies.append(cleaned)

    origins_in = state.get("origins", [])
    if not isinstance(origins_in, Sequence) or isinstance(origins_in, (str, bytes)):
        raise SessionStateError("session state 'origins' must be a list")
    origins: list[dict[str, Any]] = []
    for index, origin in enumerate(origins_in):
        if not isinstance(origin, Mapping):
            raise SessionStateError(f"origin[{index}] must be a mapping")
        extra = sorted(set(origin) - ALLOWED_ORIGIN_KEYS)
        if extra:
            raise SessionStateError(f"origin[{index}] has unsupported fields: {extra}")
        origin_url = origin.get("origin")
        if not isinstance(origin_url, str) or not origin_url:
            raise SessionStateError(f"origin[{index}] needs a non-empty 'origin'")
        items_in = origin.get("localStorage", [])
        if not isinstance(items_in, Sequence) or isinstance(items_in, (str, bytes)):
            raise SessionStateError(f"origin[{index}].localStorage must be a list")
        items: list[dict[str, str]] = []
        for item_index, item in enumerate(items_in):
            if not isinstance(item, Mapping):
                raise SessionStateError(f"origin[{index}].localStorage[{item_index}] must be a mapping")
            extra_item = sorted(set(item) - ALLOWED_LOCAL_STORAGE_KEYS)
            if extra_item:
                raise SessionStateError(
                    f"origin[{index}].localStorage[{item_index}] has unsupported fields: {extra_item}"
                )
            _check_name(item.get("name"), f"origin[{index}].localStorage[{item_index}]")
            value = item.get("value", "")
            if not isinstance(value, str):
                raise SessionStateError(
                    f"origin[{index}].localStorage[{item_index}] value must be a string"
                )
            items.append({"name": item["name"], "value": value})
        origins.append({"origin": origin_url, "localStorage": items})

    return {"cookies": cookies, "origins": origins}


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------


class SessionStore:
    """Encrypted file holding one browser session's cookies + storage state."""

    def __init__(
        self,
        path: str | os.PathLike[str],
        cipher: SessionCipher,
        *,
        store_id: str = "default",
    ) -> None:
        self.path = Path(path)
        self.cipher = cipher
        self.store_id = store_id
        self._aad = f"olamyad-browser-session:{store_id}".encode("utf-8")

    @classmethod
    def with_key(
        cls,
        path: str | os.PathLike[str],
        key: bytes,
        *,
        store_id: str = "default",
        prefer_cryptography: bool = True,
    ) -> "SessionStore":
        return cls(path, make_cipher(key, prefer_cryptography=prefer_cryptography), store_id=store_id)

    @property
    def alg(self) -> str:
        return self.cipher.alg

    def exists(self) -> bool:
        return self.path.exists()

    def save(self, state: Mapping[str, Any]) -> None:
        clean = validate_session_state(state)
        plaintext = json.dumps(clean, separators=(",", ":"), sort_keys=True).encode("utf-8")
        blob = self.cipher.encrypt(plaintext, self._aad)
        envelope = {
            "v": ENVELOPE_VERSION,
            "alg": self.cipher.alg,
            "blob": base64.b64encode(blob).decode("ascii"),
        }
        data = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".session-", suffix=".tmp"
        )
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
            os.write(fd, data)
            os.fsync(fd)
            os.close(fd)
            fd = -1
            os.replace(tmp_name, self.path)
            if os.name == "posix":
                os.chmod(self.path, 0o600)
        except Exception:
            if fd >= 0:
                os.close(fd)
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            raise SessionStoreError(f"no stored session at {self.path}")
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise SessionStoreError(f"cannot read stored session: {exc}") from exc
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SessionTamperedError("stored session envelope is not valid JSON") from exc
        if not isinstance(envelope, dict):
            raise SessionTamperedError("stored session envelope must be an object")
        if envelope.get("v") != ENVELOPE_VERSION:
            raise SessionTamperedError(f"unsupported session envelope version: {envelope.get('v')!r}")
        alg = envelope.get("alg")
        blob_text = envelope.get("blob")
        if not isinstance(alg, str) or not isinstance(blob_text, str):
            raise SessionTamperedError("stored session envelope is missing alg/blob")
        if alg != self.cipher.alg:
            raise SessionStoreError(
                f"stored session was sealed with {alg!r}, this store uses {self.cipher.alg!r}"
            )
        try:
            blob = base64.b64decode(blob_text.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
            raise SessionTamperedError("stored session blob is not valid base64") from exc
        plaintext = self.cipher.decrypt(blob, self._aad)
        try:
            state = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SessionTamperedError("decrypted session payload is not valid JSON") from exc
        return validate_session_state(state)

    def delete(self) -> None:
        try:
            self.path.unlink()
        except FileNotFoundError:
            return


def open_session_store(
    path: str | os.PathLike[str],
    *,
    key: bytes | None = None,
    env: Mapping[str, str] | None = None,
    store_id: str = "default",
    prefer_cryptography: bool = True,
    root: str | os.PathLike[str] | None = None,
) -> SessionStore:
    """Build a store from an explicit key or from the environment."""
    material = key if key is not None else load_key_from_env(env, root=root)
    cipher = make_cipher(material, prefer_cryptography=prefer_cryptography)
    return SessionStore(path, cipher, store_id=store_id)


__all__ = [
    "ALG_HMAC",
    "ALG_SEALED_BOX",
    "ALLOWED_COOKIE_KEYS",
    "ALLOWED_STATE_KEYS",
    "ENV_KEY",
    "ENV_KEY_FILE",
    "HmacAeadCipher",
    "SealedBoxCipher",
    "SessionCipher",
    "SessionKeyError",
    "SessionStateError",
    "SessionStore",
    "SessionStoreError",
    "SessionTamperedError",
    "cipher_for_alg",
    "cryptography_available",
    "decode_key",
    "default_alg",
    "encode_key",
    "ensure_key_path_outside_repo",
    "generate_key",
    "is_inside",
    "load_key_file",
    "load_key_from_env",
    "load_or_create_key_file",
    "make_cipher",
    "open_session_store",
    "repo_root",
    "validate_session_state",
    "write_key_file",
]
