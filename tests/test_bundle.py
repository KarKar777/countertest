import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
import zipfile

from harness.bundle import MAX_UPLOAD_BYTES, make_bundle


class BundleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.history = self.root / "history.sqlite3"
        self.manifest = self.root / "reviewed.json"
        self.output = self.root / "tests.zip"
        self.connection = sqlite3.connect(self.history)
        self.addCleanup(self.connection.close)
        self.connection.execute("CREATE TABLE checks(id TEXT, pair TEXT, input BLOB, result TEXT)")

        self.connection.execute("CREATE TABLE provider_events(pair TEXT, result TEXT)")

    def entry(self, pair="1-1", payload=b"2\r\n", verdict="candidate"):
        result = None if verdict is None else json.dumps({"verdict": verdict})
        run_id = "result-" + pair
        self.connection.execute("INSERT INTO checks VALUES (?, ?, ?, ?)", (run_id, pair, payload, result))
        self.connection.commit()
        return {
            "id": run_id, "pair": pair, "sha256": hashlib.sha256(payload).hexdigest(),
            "confirmed": True, "validity": "Учебный вход входит в диапазон.",
            "failure": "Проверяющий сверил с единственным правильным ответом.", "origin": "synthetic",
        }

    def pack(self, entries, *, synthetic=True):
        self.manifest.write_text(json.dumps({"format": "harness-review-v1", "checks": entries}))
        return make_bundle(self.manifest, self.history, self.output, synthetic=synthetic)

    def test_archive_contains_exact_bytes_and_is_repeatable(self):
        a, b = self.entry("10-1"), self.entry("2-3", b"1\n")
        count, size = self.pack([a, b])
        self.assertEqual((count, size), (2, self.output.stat().st_size))
        with zipfile.ZipFile(self.output) as archive:
            self.assertEqual(archive.namelist(), ["2-3.in", "10-1.in"])
            self.assertEqual(archive.read("10-1.in"), b"2\r\n")
        self.assertEqual(self.pack([b, a]), (count, size))

    def test_fail_closed(self):
        a = self.entry()
        incomplete, match = self.entry("2-3", verdict=None), self.entry("4-5", verdict="match")
        cases = [[], [a, a], [incomplete], [match]]
        for key, value in (("confirmed", False), ("confirmed", 1), ("validity", "  "),
                           ("failure", ""), ("origin", "external"), ("sha256", "incorrect"),
                           ("id", "unknown"), ("pair", "2-1"), ("pair", "../1-1")):
            cases.append([{**a, key: value}])
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                self.pack(case)
            self.assertFalse(self.output.exists())
        with self.assertRaises(ValueError):
            self.pack([a], synthetic=False)

    def test_contest_mode_requires_recorded_live_generation(self):
        entry = {**self.entry(), "origin": "organizer-qwen"}
        for record in ({}, {"mock": True}, {"mock": False, "id": "other"}):
            event = {"id": entry["id"], "verdict": "candidate", **record}
            self.connection.execute("INSERT INTO provider_events VALUES (?, ?)", (entry["pair"], json.dumps(event)))
            self.connection.commit()
            with self.assertRaisesRegex(ValueError, "живого Qwen"):
                self.pack([entry], synthetic=False)
        event = {"id": entry["id"], "verdict": "candidate", "mock": False}
        self.connection.execute("INSERT INTO provider_events VALUES (?, ?)", (entry["pair"], json.dumps(event)))
        self.connection.commit()
        self.assertEqual(self.pack([entry], synthetic=False)[0], 1)

    def test_size_limit_and_previous_archive(self):
        original = b"existing file"
        self.output.write_bytes(original)
        a = self.entry(payload=os.urandom(MAX_UPLOAD_BYTES + 1))
        with self.assertRaisesRegex(ValueError, "предел"):
            self.pack([a])
        with self.assertRaisesRegex(ValueError, "существует"):
            self.pack([self.entry("1-2")])
        self.assertEqual(self.output.read_bytes(), original)


if __name__ == "__main__":
    unittest.main()
