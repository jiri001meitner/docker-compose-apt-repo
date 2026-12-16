"""Edge cases from the security review: parsing, store, admin (server: test_review_server)."""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import threading
import unittest
from pathlib import Path

from repo_auth.accounts import Admin, AdminError
from repo_auth.auth import decide, normalize_path, parse_basic
from repo_auth.model import render_export
from repo_auth.store import ExportStore

from .helpers import NOW, TOKEN, AdminCliCase, basic, entry, export
from .tempdirs import temp_dir


class NormalizeAndParseExtraTest(unittest.TestCase):
    """Path and header forms that differ between parsers."""

    def test_paths(self) -> None:
        """Encoded slashes, scope boundaries, invalid UTF-8 and the length limit."""
        exp = export(entry(scopes=("/caddy/",)))
        auth = basic("client-one", TOKEN)

        def status(uri: str) -> int:
            return decide(exp, method="GET", uri=uri, authorization=auth, now=NOW).status

        self.assertEqual(status("/caddy%2Fx"), 200)  # Caddy file_server decodes %2F the same way
        self.assertEqual(status("/cad%2fdy/x"), 403)
        self.assertEqual(status("/caddyx/x"), 403)
        self.assertEqual(status("/caddy"), 200)
        self.assertEqual(normalize_path("/caddy/a%3Fb"), "/caddy/a?b")
        self.assertEqual(normalize_path("/caddy/a%23b"), "/caddy/a#b")
        for bad in ["/caddy/%E9", "/caddy/%C3", "/caddy/%zz"]:
            with self.subTest(bad):
                self.assertIsNone(normalize_path(bad))
        self.assertIsNotNone(normalize_path("/" + "a" * 4095))
        self.assertIsNone(normalize_path("/" + "a" * 4096))

    def test_basic_variants(self) -> None:
        """Missing separator, tab, broken padding, empty parts and non-ASCII logins."""
        good = base64.b64encode(f"client-one:{TOKEN}".encode()).decode()
        broken_padding = good.rstrip("=") if good.endswith("=") else good[:-1]
        self.assertIsNone(parse_basic("Basic" + good))
        self.assertIsNone(parse_basic("Basic\t" + good))
        self.assertIsNone(parse_basic("Basic " + broken_padding))
        self.assertIsNone(parse_basic(basic("", TOKEN)))
        self.assertIsNone(parse_basic(basic("client-one", "")))
        non_ascii = base64.b64encode("klient-é:".encode() + b"x" * 40).decode()
        self.assertIsNone(parse_basic("Basic " + non_ascii))


class StoreHealthTest(unittest.TestCase):
    """Health of the export store when the file breaks or disappears."""

    def setUp(self) -> None:
        """An export path in a temporary directory."""
        self.dir = temp_dir(self)
        self.path = os.path.join(self.dir, "clients.json")

    def write(self, data: bytes) -> None:
        """Replace the export atomically."""
        Path(self.path + ".tmp").write_bytes(data)
        os.replace(self.path + ".tmp", self.path)

    def test_degraded_states(self) -> None:
        """Broken or deleted export: unhealthy, but the last good one stays in effect."""
        store = ExportStore(self.path)
        self.assertFalse(store.health()[0])
        self.write(render_export(NOW, [entry()]))
        self.assertTrue(store.health()[0])
        self.write(b"{broken")
        ok, reason = store.health()
        self.assertFalse(ok)
        self.assertIn("last good", reason)
        self.assertIsNotNone(store.get())
        os.unlink(self.path)
        self.assertFalse(store.health()[0])
        self.assertIsNotNone(store.get())
        self.write(render_export(NOW, [entry()]))
        self.assertTrue(store.health()[0])

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_unreadable_dir_keeps_last_good(self) -> None:
        """An unreadable directory keeps the last good export and reports unhealthy."""
        self.write(render_export(NOW, [entry()]))
        store = ExportStore(self.path)
        self.assertIsNotNone(store.get())
        os.chmod(self.dir, 0)
        try:
            self.assertIsNotNone(store.get())
            self.assertFalse(store.health()[0])
        finally:
            os.chmod(self.dir, 0o700)


class AdminReviewTest(AdminCliCase):
    """repo-admin failure modes and concurrency."""

    def test_invalid_db_state_fails_loudly(self) -> None:
        """A database that yields an invalid export fails the command; the export stays."""
        self.cli("account", "add", "acme", "--name", "A", "--scope", "/caddy", "--unlimited")
        self.cli("token", "add", "acme", "--login", "acme-one")
        with sqlite3.connect(self.db) as conn:
            conn.execute(
                "UPDATE accounts SET scopes = ? WHERE id = 'acme'", (json.dumps(["/caddy"]),)
            )
        before = Path(self.export).read_bytes()
        code, _, err = self.cli("account", "block", "acme")
        self.assertEqual(code, 1)
        self.assertIn("invalid export", err)
        self.assertEqual(Path(self.export).read_bytes(), before)

    @unittest.skipIf(os.geteuid() == 0, "root ignores permissions")
    def test_token_printed_only_after_export(self) -> None:
        """When the export cannot be written, no token is printed."""
        self.cli("account", "add", "acme", "--name", "A", "--scope", "/", "--unlimited")
        os.chmod(os.path.dirname(self.export), 0o500)
        try:
            code, out, err = self.cli("token", "add", "acme", "--login", "acme-one")
        finally:
            os.chmod(os.path.dirname(self.export), 0o700)
        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("cannot write export", err)

    def test_sync_leaves_manual_tokens(self) -> None:
        """token sync never revokes tokens it did not create."""
        self.cli("account", "ensure", "linuxadm", "--name", "H", "--scope", "/", "--unlimited")
        self.cli("token", "add", "linuxadm", "--login", "manual-one")
        self.cli("token", "sync", "linuxadm", stdin=json.dumps({"host-a1": "a" * 64}))
        self.assertEqual(self.active(), {"manual-one", "host-a1"})
        self.assertEqual(self.marker("token", "sync", "linuxadm", stdin="{}"), "CHANGED")
        self.assertEqual(self.active(), {"manual-one"})

    def test_ensure_keeps_block(self) -> None:
        """account ensure does not lift a block."""
        ensure = ("account", "ensure", "acme", "--name", "A", "--scope", "/", "--unlimited")
        self.cli(*ensure)
        self.cli("token", "add", "acme", "--login", "acme-one")
        self.cli("account", "block", "acme")
        self.assertEqual(self.marker(*ensure), "OK")
        self.assertTrue(self.exported().tokens["acme-one"].blocked)

    def test_concurrent_admins_end_with_latest_state(self) -> None:
        """Parallel repo-admin runs never leave an export older than the database."""
        self.cli("account", "add", "acme", "--name", "A", "--scope", "/", "--unlimited")
        logins = [f"acme-{i:02d}" for i in range(12)]
        errors: list[str] = []

        # run() swaps the global stdout, so drive the Admin API from threads instead.
        def worker(login: str) -> None:
            admin = Admin(self.db, self.export)
            try:
                admin.token_add("acme", login, None)
                admin.write_export()
            except (AdminError, sqlite3.Error, OSError) as exc:
                errors.append(repr(exc))
            finally:
                admin.close()

        threads = [threading.Thread(target=worker, args=(login,)) for login in logins]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.active(), set(logins))

    def test_wal_files_private(self) -> None:
        """The database and its WAL files are readable by the owner only."""
        self.cli("account", "add", "acme", "--name", "A", "--scope", "/", "--unlimited")
        for name in os.listdir(os.path.dirname(self.db)):
            with self.subTest(name):
                mode = os.stat(os.path.join(os.path.dirname(self.db), name)).st_mode
                self.assertEqual(mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main()
