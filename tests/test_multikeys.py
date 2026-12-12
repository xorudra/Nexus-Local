"""Multi-key system (owner order 2026-12-12): Relay + FreeLLMAPI
removed; each AI holds multiple keys with rotation.

Unit: migration (direct=Key 1, relay=Key 2, dedupe, unknown entries
preserved), enabled/toggle filtering, _v1 rotation on failure.
Endpoint: /api/multikeys auth + add/toggle/remove, /updatekeys
redirect, integrations page shape.

Run:  python3 -m unittest tests.test_multikeys -v
"""
import hashlib
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(APP))
from key_security import encrypt_keys, decrypt_keys  # noqa: E402
import server as srv  # noqa: E402

# Unit tests must never touch the real app/keytoggles.json.
srv.KEYTOGGLES_PATH = Path(tempfile.mkdtemp(
    prefix="nexus-toggles-")) / "keytoggles.json"

MASTER = "multi-master-123"
FRIEND_PW = "museai-pass-123"
RESTORE = "multi-restore"


def _hash_pw(pw):
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, 210000)
    return f"pbkdf2$210000${salt.hex()}${dk.hex()}"


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class MigrationUnit(unittest.TestCase):
    def test_direct_and_relay_become_key1_key2(self):
        keys = {"groq": "gsk_direct1111", "relay_groq": "gsk_second4444",
                "google": "AIza_direct2222", "relay_gemini": "AIza_second5555"}
        self.assertTrue(srv._migrate_multi_keys(keys))
        self.assertEqual(srv._enabled_keys(keys, "groq"),
                         ["gsk_direct1111", "gsk_second4444"])
        self.assertEqual(srv._enabled_keys(keys, "google"),
                         ["AIza_direct2222", "AIza_second5555"])
        self.assertEqual(keys["groq"], "gsk_direct1111")
        self.assertNotIn("relay_groq", keys)
        self.assertNotIn("relay_gemini", keys)
        # Idempotent.
        self.assertFalse(srv._migrate_multi_keys(keys))

    def test_dedupe_identical_keys(self):
        keys = {"groq": "same-key", "relay_groq": "same-key"}
        srv._migrate_multi_keys(keys)
        self.assertEqual(srv._enabled_keys(keys, "groq"), ["same-key"])

    def test_unknown_entries_preserved(self):
        keys = {"groq": "gsk_a", "freellmapi": "fl-key",
                "freellmapi_url": "http://127.0.0.1:3001",
                "custom_relay_foo": "ck", "custom_relay_foo_url": "https://x/v1",
                "custom_fl_bar": "fk", "_totp_secret": "s3cret"}
        srv._migrate_multi_keys(keys)
        for k in ("freellmapi", "freellmapi_url", "custom_relay_foo",
                  "custom_relay_foo_url", "custom_fl_bar", "_totp_secret"):
            self.assertIn(k, keys)

    def test_toggle_skips_key_and_syncs_primary(self):
        keys = {"groq": "k1"}
        srv._migrate_multi_keys(keys)
        keys["_multi"]["groq"].append({"key": "k2", "enabled": True})
        keys["_multi"]["groq"][0]["enabled"] = False
        srv._sync_primary_key(keys, "groq")
        self.assertEqual(srv._enabled_keys(keys, "groq"), ["k2"])
        self.assertEqual(keys["groq"], "k2")
        keys["_multi"]["groq"][1]["enabled"] = False
        srv._sync_primary_key(keys, "groq")
        self.assertNotIn("groq", keys)

    def test_no_relay_providers_registered(self):
        self.assertFalse(any(p.startswith("relay_")
                             for p in srv.PROVIDER_NAMES))
        self.assertFalse(any(p.startswith("relay_")
                             for p, _m in srv._V1_LANES))
        self.assertFalse(any(p.startswith("relay_")
                             for p in srv._DEFAULT_MODELS))


class TogglePersistenceUnit(unittest.TestCase):
    def test_toggle_persists_across_reload_and_hides_raw_key(self):
        keys = {"groq": "gsk_direct1111", "relay_groq": "gsk_second4444"}
        srv._migrate_multi_keys(keys)
        keys["_multi"]["groq"][1]["enabled"] = False
        srv._persist_key_toggles(keys, "groq")
        raw = srv.KEYTOGGLES_PATH.read_text()
        self.assertNotIn("gsk_second4444", raw)
        self.assertNotIn("gsk_direct1111", raw)
        self.assertEqual(
            oct(srv.KEYTOGGLES_PATH.stat().st_mode & 0o777), "0o600")
        # Simulated restart: fresh vault dict, flags re-applied.
        fresh = {"groq": "gsk_direct1111",
                 "_multi": {"groq": [
                     {"key": "gsk_direct1111", "enabled": True},
                     {"key": "gsk_second4444", "enabled": True}]}}
        srv._migrate_multi_keys(fresh)
        self.assertEqual(srv._enabled_keys(fresh, "groq"),
                         ["gsk_direct1111"])
        self.assertEqual(fresh["groq"], "gsk_direct1111")
        # Toggle back on: flag cleaned, both enabled after reload.
        fresh["_multi"]["groq"][1]["enabled"] = True
        srv._persist_key_toggles(fresh, "groq")
        again = {"groq": "gsk_direct1111",
                 "_multi": {"groq": [
                     {"key": "gsk_direct1111", "enabled": True},
                     {"key": "gsk_second4444", "enabled": False}]}}
        srv._migrate_multi_keys(again)
        self.assertEqual(srv._enabled_keys(again, "groq"),
                         ["gsk_direct1111", "gsk_second4444"])


class RotationUnit(unittest.TestCase):
    def setUp(self):
        self._real = srv._upstream_call
        self._real_keys = srv.Handler.keys

    def tearDown(self):
        srv._upstream_call = self._real
        srv.Handler.keys = self._real_keys

    def test_v1_rotation_bad_key1_good_key2(self):
        srv.Handler.keys = {"groq": "bad1111",
                            "_multi": {"groq": [
                                {"key": "bad1111", "enabled": True},
                                {"key": "good2222", "enabled": True}]}}
        seen = []

        def fake(prov, path, payload=None, key="", timeout=60):
            seen.append(key)
            if key == "bad1111":
                raise HTTPError("u", 429, "rate", None, None)
            return {"choices": [{"message": {"content": "OK"}}]}

        srv._upstream_call = fake
        data = srv._v1_upstream_call("groq", "/chat/completions", {})
        self.assertEqual(seen, ["bad1111", "good2222"])
        self.assertEqual(data["choices"][0]["message"]["content"], "OK")
        self.assertEqual(srv._key_status("groq", "bad1111"), "rate limited")
        self.assertEqual(srv._key_status("groq", "good2222"), "working")

    def test_v1_rotation_skips_disabled(self):
        srv.Handler.keys = {"groq": "good2222",
                            "_multi": {"groq": [
                                {"key": "bad1111", "enabled": False},
                                {"key": "good2222", "enabled": True}]}}
        seen = []

        def fake(prov, path, payload=None, key="", timeout=60):
            seen.append(key)
            return {"ok": True}

        srv._upstream_call = fake
        srv._v1_upstream_call("groq", "/models")
        self.assertEqual(seen, ["good2222"])


class EndpointFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="nexus-multi-"))
        skip = {"access.json", "keys.enc", "users.enc", "access.enc",
                "provider_status.json", "settings.json", "settings.enc",
                "audit.jsonl", "usage.jsonl", "telemetry.enc"}
        for name in os.listdir(APP):
            if name in skip or name in ("chats", "userkeys",
                                        "userintegrations"):
                continue
            src = APP / name
            if src.is_dir():
                shutil.copytree(src, cls.tmp / name)
            elif name.endswith((".py", ".json", ".html", ".ico", ".svg",
                                ".png")):
                shutil.copy(src, cls.tmp / name)
        access = {"museai": _hash_pw(FRIEND_PW)}
        # Legacy vault: direct + relay keys, pre-migration shape.
        encrypt_keys({"groq": "gsk_direct1111",
                      "relay_groq": "gsk_second4444"},
                     MASTER, cls.tmp / "keys.enc")
        encrypt_keys(access, MASTER, cls.tmp / "users.enc")
        encrypt_keys(access, RESTORE, cls.tmp / "access.enc")
        for d in ("chats", "userkeys", "userintegrations"):
            (cls.tmp / d).mkdir(exist_ok=True)
        cls.port = _free_port()
        env = dict(os.environ)
        env.update({"HOST": "127.0.0.1", "PORT": str(cls.port),
                    "NEXUS_RESTORE_KEY": RESTORE,
                    "PYTHONPATH": str(cls.tmp),
                    "no_proxy": "127.0.0.1,localhost",
                    "NO_PROXY": "127.0.0.1,localhost"})
        cls.log = open(cls.tmp / "server.log", "wb")
        cls.proc = subprocess.Popen(
            [sys.executable, str(cls.tmp / "server.py")],
            cwd=str(cls.tmp), env=env,
            stdout=cls.log, stderr=subprocess.STDOUT)
        for _ in range(80):
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{cls.port}/health",
                        timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("fixture server did not start")

    @classmethod
    def tearDownClass(cls):
        try:
            cls.proc.terminate()
            cls.proc.wait(timeout=10)
        except Exception:
            try:
                cls.proc.kill()
            except Exception:
                pass
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _call(self, method, path, body=None, cookie=""):
        conn = http.client.HTTPConnection("127.0.0.1", self.port,
                                          timeout=30)
        headers = {"Content-Type": "application/json"}
        if cookie:
            headers["Cookie"] = cookie
        conn.request(method, path,
                     body=json.dumps(body) if body is not None else None,
                     headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode()
        sc = resp.getheader("Set-Cookie") or ""
        loc = resp.getheader("Location") or ""
        conn.close()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"_raw": raw}
        return resp.status, parsed, sc.split(";")[0], loc

    def _login(self, password):
        st, j, cookie, _ = self._call("POST", "/api/login",
                                      {"password": password})
        self.assertEqual(st, 200, str(j)[:200])
        return cookie

    def test_01_migration_on_admin_login_and_list(self):
        cookie = self._login(MASTER)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "list", "provider": "groq"}, cookie)
        self.assertEqual(st, 200, str(j)[:200])
        self.assertEqual([k["masked"] for k in j["keys"]],
                         ["***1111", "***4444"])
        self.assertTrue(all(k["enabled"] for k in j["keys"]))
        # Persisted in new shape, relay slot gone.
        stored = decrypt_keys(self.tmp / "keys.enc", MASTER)
        self.assertNotIn("relay_groq", stored)
        self.assertEqual(len(stored["_multi"]["groq"]), 2)

    def test_02_add_remove_require_master_toggle_does_not(self):
        cookie = self._login(MASTER)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "add", "provider": "groq", "key": "gsk_third6666",
             "password": "wrong-password"}, cookie)
        self.assertEqual(st, 401)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "add", "provider": "groq", "key": "gsk_third6666",
             "password": MASTER}, cookie)
        self.assertEqual(st, 200, str(j)[:200])
        self.assertEqual(len(j["keys"]), 3)
        # Toggle: NO master password (owner order 2026-12-12).
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "toggle", "provider": "groq", "index": 2}, cookie)
        self.assertEqual(st, 200, str(j)[:200])
        self.assertFalse(j["keys"][2]["enabled"])
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "toggle", "provider": "groq", "index": 2}, cookie)
        self.assertEqual(st, 200)
        self.assertTrue(j["keys"][2]["enabled"])
        # Remove still requires the master password.
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "remove", "provider": "groq", "index": 2,
             "password": "wrong-password"}, cookie)
        self.assertEqual(st, 401)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "remove", "provider": "groq", "index": 2,
             "password": MASTER}, cookie)
        self.assertEqual(st, 200)
        self.assertEqual(len(j["keys"]), 2)

    def test_03_friend_cannot_manage_keys(self):
        cookie = self._login(FRIEND_PW)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "list", "provider": "groq"}, cookie)
        self.assertEqual(st, 403)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "toggle", "provider": "groq", "index": 0}, cookie)
        self.assertEqual(st, 403)

    def test_04_old_updatekeys_redirects(self):
        cookie = self._login(MASTER)
        st, j, _, loc = self._call("GET", "/updatekeys", cookie=cookie)
        self.assertEqual(st, 302)
        self.assertEqual(loc, "/integrations")
        st, j, _, _ = self._call("POST", "/updatekeys", {}, cookie)
        self.assertEqual(st, 410)

    def test_05_integrations_page_shape(self):
        cookie = self._login(MASTER)
        st, j, _, _ = self._call("GET", "/integrations", cookie=cookie)
        self.assertEqual(st, 200)
        html = j["_raw"]
        self.assertIn("data-keys", html)
        self.assertIn("mkList", html)
        self.assertNotIn("freellmapi', kind:'link'", html)
        self.assertNotIn('id="nav-keys"', html)


    def test_06_toggle_survives_server_restart(self):
        cookie = self._login(MASTER)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "toggle", "provider": "groq", "index": 1}, cookie)
        self.assertEqual(st, 200, str(j)[:200])
        self.assertEqual([k["enabled"] for k in j["keys"]],
                         [True, False])
        # State file holds hashes only, never raw keys.
        raw = (self.tmp / "keytoggles.json").read_text()
        self.assertNotIn("gsk_second4444", raw)
        self.assertNotIn("gsk_direct1111", raw)
        # Restart the fixture server on the same data dir + port.
        type(self).proc.terminate()
        type(self).proc.wait(timeout=10)
        env = dict(os.environ)
        env.update({"HOST": "127.0.0.1", "PORT": str(self.port),
                    "NEXUS_RESTORE_KEY": RESTORE,
                    "PYTHONPATH": str(self.tmp),
                    "no_proxy": "127.0.0.1,localhost",
                    "NO_PROXY": "127.0.0.1,localhost"})
        type(self).proc = subprocess.Popen(
            [sys.executable, str(self.tmp / "server.py")],
            cwd=str(self.tmp), env=env,
            stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(80):
            try:
                with urllib.request.urlopen(
                        f"http://127.0.0.1:{self.port}/health",
                        timeout=3) as r:
                    if r.status == 200:
                        break
            except Exception:
                time.sleep(0.25)
        else:
            raise RuntimeError("fixture server did not restart")
        cookie = self._login(MASTER)
        st, j, _, _ = self._call(
            "POST", "/api/multikeys",
            {"action": "list", "provider": "groq"}, cookie)
        self.assertEqual(st, 200, str(j)[:200])
        self.assertEqual([k["enabled"] for k in j["keys"]],
                         [True, False])


if __name__ == "__main__":
    unittest.main()
