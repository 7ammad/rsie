import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chat_capture import SCHEMA, scan_file
from review_index import select_cases, SECRET
from schedule_gate import differences


class BehaviorRegressionTests(unittest.TestCase):
    def test_quoted_credential_fields_are_withheld(self):
        for text in ('{"password":"not-real"}', '{"api_key": "not-real"}', "authorization: fake"):
            self.assertIsNotNone(SECRET.search(text))

    def test_global_history_obligation_is_compared(self):
        job = dict(id="daily", frequency="daily", at="08:00", timezone="UTC")
        self.assertEqual(differences({"jobs":[job], "history_days":90}, {"jobs":[job]}),
                         ["source document field differs: history_days"])

    def test_missing_weekly_job_and_disabled_replacement(self):
        daily = dict(id="daily", frequency="daily", at="08:00", timezone="UTC")
        weekly = dict(id="weekly", frequency="Saturday", at="10:00", timezone="UTC")
        expected = {"jobs": [daily, weekly]}
        self.assertEqual(differences(expected, {"jobs": [daily]}), ["missing job weekly"])
        self.assertEqual(differences(expected, {"jobs": [daily, dict(weekly, enabled=False)]}),
                         ["weekly: enabled differs from the source"])
        self.assertEqual(differences(expected, expected), [])

    def test_interruption_before_final_preserves_both_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            transcript = folder/'example.jsonl'
            entries = [("user", None, "Send both reports"), ("assistant", "commentary", "Working on it"),
                       ("user", None, "Use PDF"), ("assistant", "final_answer", "One PDF attached"),
                       ("user", None, "You missed one report")]
            with transcript.open("w", encoding="utf-8") as f:
                for i, (role, phase, content) in enumerate(entries):
                    row = {"type":"response_item", "timestamp":f"2026-11-07T12:00:0{i}Z",
                           "payload":{"type":"message", "role":role, "phase":phase,
                                      "content":[{"type":"text","text":content}]}}
                    f.write(json.dumps(row)+"\n")
            dbfile = folder/'db.sqlite'
            db = sqlite3.connect(dbfile)
            try:
                db.executescript(SCHEMA)
                self.assertEqual(scan_file(db, transcript, "codex", "2026-11-01"), [])
            finally:
                db.close()
            packets, provenance = select_cases(dbfile, set(), 3)
            self.assertEqual(len(packets), 1)
            packet = packets[0]
            self.assertEqual(packet["request"], "Send both reports\nUse PDF")
            self.assertEqual(packet["response"], "One PDF attached")
            self.assertEqual(packet["evidence"], "You missed one report")
            self.assertEqual(len(provenance[packet['id']]), 4)
