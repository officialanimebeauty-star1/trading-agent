from __future__ import annotations

import base64
import inspect
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path

from olamyad_agent.browser import login_flow as login_flow_module
from olamyad_agent.browser import session_store as ss
from olamyad_agent.browser.session_store import (
    ALG_HMAC,
    ALG_SEALED_BOX,
    ENV_KEY,
    ENV_KEY_FILE,
    SessionKeyError,
    SessionStateError,
    SessionStore,
    SessionStoreError,
    SessionTamperedError,
    cipher_for_alg,
    decode_key,
    encode_key,
    ensure_key_path_outside_repo,
    generate_key,
    is_inside,
    load_key_file,
    load_key_from_env,
    load_or_create_key_file,
    make_cipher,
    open_session_store,
    repo_root,
    validate_session_state,
    write_key_file,
)

FORBIDDEN_PARAM_NAMES = {"password", "passwd", "pwd", "passphrase"}


def sample_state(marker: str = "S3SSION-COOKIE-MARKER-9f2c") -> dict:
    return {
        "cookies": [
            {
                "name": "session_id",
                "value": marker,
                "domain": ".platform.example.invalid",
                "path": "/",
                "expires": 1893456000,
                "httpOnly": True,
                "secure": True,
                "sameSite": "Lax",
            }
        ],
        "origins": [
            {
                "origin": "https://platform.example.invalid",
                "localStorage": [{"name": "auth_token", "value": "local-" + marker}],
            }
        ],
    }


class SessionStoreTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmpdir = Path(self._tmp.name)
        self.path = self.tmpdir / "session.enc"
        self.key = bytes(range(32))

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestCipherBackends(SessionStoreTestCase):
    def test_default_backend_is_sealed_box_when_cryptography_present(self) -> None:
        cipher = make_cipher(self.key)
        if ss.cryptography_available():
            self.assertEqual(cipher.alg, ALG_SEALED_BOX)
        else:  # pragma: no cover - cryptography is present in this environment
            self.assertEqual(cipher.alg, ALG_HMAC)

    def test_roundtrip_default_backend(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        self.assertEqual(store.load(), sample_state())

    def test_roundtrip_hmac_fallback_backend(self) -> None:
        store = SessionStore.with_key(self.path, self.key, prefer_cryptography=False)
        self.assertEqual(store.alg, ALG_HMAC)
        store.save(sample_state())
        loaded = store.load()
        self.assertEqual(loaded, sample_state())

    def test_roundtrip_sealed_box_directly(self) -> None:
        if not ss.cryptography_available():
            self.skipTest("cryptography not installed")
        store = SessionStore.with_key(self.path, self.key, prefer_cryptography=True)
        self.assertEqual(store.alg, ALG_SEALED_BOX)
        store.save(sample_state())
        self.assertEqual(store.load()["cookies"][0]["value"], "S3SSION-COOKIE-MARKER-9f2c")

    def test_same_state_encrypts_differently_each_save(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        first = self.path.read_bytes()
        store.save(sample_state())
        second = self.path.read_bytes()
        self.assertNotEqual(first, second)

    def test_fallback_cipher_rejects_tampered_blob(self) -> None:
        cipher = make_cipher(self.key, prefer_cryptography=False)
        blob = cipher.encrypt(b"hello", b"aad")
        tampered = blob[:-1] + bytes([blob[-1] ^ 0x01])
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(tampered, b"aad")
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(blob, b"other-aad")
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(blob[:10], b"aad")

    def test_sealed_box_cipher_rejects_tampered_blob(self) -> None:
        if not ss.cryptography_available():
            self.skipTest("cryptography not installed")
        cipher = make_cipher(self.key, prefer_cryptography=True)
        blob = cipher.encrypt(b"hello", b"aad")
        tampered = blob[:-1] + bytes([blob[-1] ^ 0x01])
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(tampered, b"aad")
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(blob, b"other-aad")
        with self.assertRaises(SessionTamperedError):
            cipher.decrypt(b"short", b"aad")

    def test_cipher_for_alg_rebuilds_backend(self) -> None:
        if ss.cryptography_available():
            self.assertEqual(cipher_for_alg(ALG_SEALED_BOX, self.key).alg, ALG_SEALED_BOX)
        self.assertEqual(cipher_for_alg(ALG_HMAC, self.key).alg, ALG_HMAC)
        with self.assertRaises(SessionTamperedError):
            cipher_for_alg("rot13", self.key)

    def test_make_cipher_validates_key_length(self) -> None:
        with self.assertRaises(SessionKeyError):
            make_cipher(b"short")
        with self.assertRaises(SessionKeyError):
            make_cipher("not-bytes")  # type: ignore[arg-type]


class TestSessionStoreFile(SessionStoreTestCase):
    def test_save_creates_owner_only_file(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        self.assertTrue(store.exists())
        if os.name == "posix":
            mode = stat.S_IMODE(self.path.stat().st_mode)
            self.assertEqual(mode, 0o600)
        leftovers = [p.name for p in self.tmpdir.iterdir() if p.name.startswith(".session-")]
        self.assertEqual(leftovers, [])

    def test_never_writes_plaintext(self) -> None:
        marker = "S3SSION-COOKIE-MARKER-9f2c"
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state(marker))
        raw = self.path.read_bytes()
        self.assertNotIn(marker.encode(), raw)
        self.assertNotIn(b"local-" + marker.encode(), raw)
        self.assertNotIn(b"session_id", raw)
        self.assertNotIn(b"auth_token", raw)
        self.assertNotIn(b"platform.example.invalid", raw)

    def test_envelope_records_version_and_algorithm(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        envelope = json.loads(self.path.read_text())
        self.assertEqual(envelope["v"], 1)
        self.assertEqual(envelope["alg"], store.alg)
        self.assertIn("blob", envelope)

    def test_tampered_ciphertext_is_detected(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        envelope = json.loads(self.path.read_text())
        blob = bytearray(base64.b64decode(envelope["blob"]))
        blob[-1] ^= 0x01
        envelope["blob"] = base64.b64encode(bytes(blob)).decode()
        self.path.write_text(json.dumps(envelope))
        with self.assertRaises(SessionTamperedError):
            store.load()

    def test_tampered_ciphertext_detected_on_fallback_backend(self) -> None:
        store = SessionStore.with_key(self.path, self.key, prefer_cryptography=False)
        store.save(sample_state())
        envelope = json.loads(self.path.read_text())
        blob = bytearray(base64.b64decode(envelope["blob"]))
        blob[20] ^= 0x10
        envelope["blob"] = base64.b64encode(bytes(blob)).decode()
        self.path.write_text(json.dumps(envelope))
        with self.assertRaises(SessionTamperedError):
            store.load()

    def test_tampered_header_is_detected(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        envelope = json.loads(self.path.read_text())
        envelope["v"] = 99
        self.path.write_text(json.dumps(envelope))
        with self.assertRaises(SessionTamperedError):
            store.load()

    def test_algorithm_mismatch_raises_store_error(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        envelope = json.loads(self.path.read_text())
        envelope["alg"] = ALG_HMAC if envelope["alg"] == ALG_SEALED_BOX else ALG_SEALED_BOX
        self.path.write_text(json.dumps(envelope))
        with self.assertRaises(SessionStoreError) as ctx:
            store.load()
        self.assertNotIsInstance(ctx.exception, SessionTamperedError)

    def test_wrong_key_is_rejected(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        other = SessionStore.with_key(self.path, bytes(reversed(self.key)))
        with self.assertRaises(SessionTamperedError):
            other.load()

    def test_different_store_id_is_bound_through_aad(self) -> None:
        store = SessionStore.with_key(self.path, self.key, store_id="account-a")
        store.save(sample_state())
        other = SessionStore.with_key(self.path, self.key, store_id="account-b")
        with self.assertRaises(SessionTamperedError):
            other.load()

    def test_corrupt_json_is_rejected(self) -> None:
        self.path.write_text("{not json")
        store = SessionStore.with_key(self.path, self.key)
        with self.assertRaises(SessionTamperedError):
            store.load()

    def test_bad_base64_is_rejected(self) -> None:
        self.path.write_text(json.dumps({"v": 1, "alg": ALG_HMAC, "blob": "!!!not-base64!!!"}))
        store = SessionStore.with_key(self.path, self.key, prefer_cryptography=False)
        with self.assertRaises(SessionTamperedError):
            store.load()

    def test_missing_file_raises_store_error(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        self.assertFalse(store.exists())
        with self.assertRaises(SessionStoreError):
            store.load()

    def test_delete_removes_file_and_is_idempotent(self) -> None:
        store = SessionStore.with_key(self.path, self.key)
        store.save(sample_state())
        store.delete()
        self.assertFalse(store.exists())
        store.delete()

    def test_unknown_algorithm_in_envelope_rejected(self) -> None:
        self.path.write_text(json.dumps({"v": 1, "alg": "rot13", "blob": "AAAA"}))
        store = SessionStore.with_key(self.path, self.key)
        with self.assertRaises(SessionStoreError):
            store.load()


class TestSessionStateValidation(unittest.TestCase):
    def test_accepts_cookies_only(self) -> None:
        state = {"cookies": [{"name": "sid", "value": "abc", "domain": ".x.invalid", "path": "/"}]}
        cleaned = validate_session_state(state)
        self.assertEqual(cleaned["origins"], [])
        self.assertEqual(cleaned["cookies"][0]["name"], "sid")

    def test_accepts_url_cookie(self) -> None:
        cleaned = validate_session_state(
            {"cookies": [{"name": "sid", "value": "abc", "url": "https://x.invalid/"}]}
        )
        self.assertEqual(cleaned["cookies"][0]["url"], "https://x.invalid/")

    def test_rejects_top_level_password_field(self) -> None:
        with self.assertRaises(SessionStateError) as ctx:
            validate_session_state({"cookies": [], "password": "hunter2"})
        self.assertIn("password", str(ctx.exception))

    def test_rejects_credential_named_cookie(self) -> None:
        with self.assertRaises(SessionStateError):
            validate_session_state(
                {"cookies": [{"name": "user_password", "value": "x", "domain": ".x.invalid"}]}
            )

    def test_rejects_credential_field_inside_cookie(self) -> None:
        with self.assertRaises(SessionStateError):
            validate_session_state(
                {
                    "cookies": [
                        {"name": "sid", "value": "x", "domain": ".x.invalid", "passwd": "secret"}
                    ]
                }
            )

    def test_rejects_credential_named_local_storage_item(self) -> None:
        with self.assertRaises(SessionStateError):
            validate_session_state(
                {
                    "origins": [
                        {
                            "origin": "https://x.invalid",
                            "localStorage": [{"name": "account_password", "value": "x"}],
                        }
                    ]
                }
            )

    def test_rejects_unknown_top_level_fields(self) -> None:
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": [], "headers": {"Authorization": "Bearer x"}})

    def test_rejects_cookie_without_domain_or_url(self) -> None:
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": [{"name": "sid", "value": "x"}]})

    def test_rejects_non_mapping_and_bad_types(self) -> None:
        for bad in (None, [], "state", 3):
            with self.assertRaises(SessionStateError):
                validate_session_state(bad)
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": "not-a-list"})
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": [{"name": "sid", "value": 5, "domain": "x"}]})
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": [{"name": "sid", "value": "v", "domain": "x", "secure": "yes"}]})
        with self.assertRaises(SessionStateError):
            validate_session_state({"cookies": [{"name": "sid", "value": "v", "domain": "x", "expires": True}]})

    def test_save_refuses_credential_state_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.enc"
            store = SessionStore.with_key(path, b"k" * 32)
            with self.assertRaises(SessionStateError):
                store.save({"cookies": [], "password": "hunter2"})
            self.assertFalse(path.exists())


class TestKeyManagement(unittest.TestCase):
    def test_generate_and_encode_roundtrip(self) -> None:
        key = generate_key()
        self.assertEqual(len(key), 32)
        self.assertEqual(decode_key(encode_key(key)), key)
        self.assertEqual(decode_key(key.hex()), key)

    def test_decode_key_rejects_bad_input(self) -> None:
        with self.assertRaises(SessionKeyError):
            decode_key("")
        with self.assertRaises(SessionKeyError):
            decode_key("tooshort")
        with self.assertRaises(SessionKeyError):
            decode_key("!" * 44)

    def test_write_and_load_key_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "keys" / "session.key"
            written = write_key_file(path)
            self.assertEqual(written, path.resolve())
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            key = load_key_file(path)
            self.assertEqual(len(key), 32)
            self.assertEqual(key, load_key_file(path))
            with self.assertRaises(FileExistsError):
                write_key_file(path)

    def test_load_or_create_key_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.key"
            first = load_or_create_key_file(path)
            second = load_or_create_key_file(path)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 32)

    def test_key_file_inside_repo_is_refused(self) -> None:
        inside = repo_root() / "should-not-be-created.key"
        with self.assertRaises(SessionKeyError):
            ensure_key_path_outside_repo(inside)
        with self.assertRaises(SessionKeyError):
            write_key_file(inside)
        self.assertFalse(inside.exists())
        self.assertTrue(is_inside(inside))
        self.assertTrue(is_inside(repo_root() / "src" / "x.key"))
        self.assertFalse(is_inside(Path(tempfile.gettempdir()) / "session.key"))

    def test_loose_permissions_rejected(self) -> None:
        if os.name != "posix":  # pragma: no cover
            self.skipTest("posix permissions only")
        with tempfile.TemporaryDirectory() as tmp:
            path = write_key_file(Path(tmp) / "session.key")
            os.chmod(path, 0o644)
            with self.assertRaises(SessionKeyError):
                load_key_file(path)

    def test_load_key_from_env_file_then_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "session.key"
            key = load_key_from_env({ENV_KEY_FILE: str(key_file)})
            self.assertTrue(key_file.exists())
            self.assertEqual(load_key_from_env({ENV_KEY_FILE: str(key_file)}), key)
            env_key = encode_key(generate_key())
            self.assertEqual(load_key_from_env({ENV_KEY: env_key}), decode_key(env_key))

    def test_load_key_from_env_missing_raises(self) -> None:
        with self.assertRaises(SessionKeyError):
            load_key_from_env({})
        with self.assertRaises(SessionKeyError):
            load_key_from_env({ENV_KEY: "bad"})

    def test_open_session_store_uses_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            key = generate_key()
            path = Path(tmp) / "nested" / "session.enc"
            store = open_session_store(path, env={ENV_KEY: encode_key(key)})
            store.save(sample_state())
            again = open_session_store(path, env={ENV_KEY: encode_key(key)})
            self.assertEqual(again.load(), sample_state())

    def test_open_session_store_with_explicit_key(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "session.enc"
            store = open_session_store(path, key=b"z" * 32)
            store.save(sample_state())
            self.assertEqual(store.load()["cookies"][0]["name"], "session_id")


class TestNoPasswordSurface(unittest.TestCase):
    """The session-store and login APIs must never accept a password argument."""

    def _iter_callables(self, module):
        for name, member in vars(module).items():
            if name.startswith("__"):
                continue
            if inspect.isfunction(member) and member.__module__ == module.__name__:
                yield name, member
            elif inspect.isclass(member) and member.__module__ == module.__name__:
                for method_name, method in vars(member).items():
                    if inspect.isfunction(method) or isinstance(method, (classmethod, staticmethod)):
                        fn = method.__func__ if isinstance(method, (classmethod, staticmethod)) else method
                        yield f"{name}.{method_name}", fn

    def test_no_parameter_is_named_like_a_password(self) -> None:
        for module in (ss, login_flow_module):
            for qualname, fn in self._iter_callables(module):
                params = inspect.signature(fn).parameters
                for param in params:
                    self.assertNotIn(
                        param.lower(),
                        FORBIDDEN_PARAM_NAMES,
                        f"{module.__name__}.{qualname} takes a password-like parameter {param!r}",
                    )

    def test_no_function_or_class_name_mentions_password(self) -> None:
        for module in (ss, login_flow_module):
            for name, member in vars(module).items():
                if name.startswith("__"):
                    continue
                if inspect.isfunction(member) or inspect.isclass(member):
                    if getattr(member, "__module__", None) != module.__name__:
                        continue
                    for token in FORBIDDEN_PARAM_NAMES:
                        self.assertNotIn(token, name.lower(), f"{module.__name__}.{name}")

    def test_module_has_no_credential_storage_helpers(self) -> None:
        source = inspect.getsource(ss).lower()
        for forbidden in ("def store_password", "def save_password", "def set_password", "def enter_password"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main()
