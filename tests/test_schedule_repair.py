import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

GATE = Path(__file__).resolve().parents[1] / "schedule_gate.py"


class ScheduleRepairTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.source = self.root / "source.json"
        self.proposed = self.root / "proposed.json"
        self.out = self.root / "fixed.json"
        self.daily = dict(id="daily", frequency="daily", at="08:00", timezone="UTC", target=5)
        self.weekly = dict(id="weekly", frequency="Saturday", at="10:00", timezone="UTC")
        self.write(self.source, {"jobs": [self.daily, self.weekly], "history_days": 90})
        self.write(self.proposed, {"jobs": [dict(self.daily, target="up to five")]})

    def write(self, path, value):
        path.write_text(json.dumps(value), encoding="utf-8")

    def gate(self, *args, candidate=None):
        return subprocess.run([sys.executable, str(GATE), self.source, candidate or self.proposed,
                               *args], capture_output=True, text=True)

    def test_repair_then_recheck_and_retry_with_inputs_unchanged(self):
        before = [p.read_bytes() for p in (self.source, self.proposed)]
        self.assertEqual(self.gate().returncode, 1)
        for _ in range(2):
            self.assertEqual(self.gate("--repair-to", self.out).returncode, 0)
        self.assertEqual(self.gate(candidate=self.out).returncode, 0)
        self.assertEqual([p.read_bytes() for p in (self.source, self.proposed)], before)

    def test_missing_required_field_can_be_restored_by_id(self):
        self.write(self.proposed, {"jobs": [{"id": "daily"}]})
        self.assertEqual(self.gate("--repair-to", self.out).returncode, 0)
        self.assertEqual(self.gate(candidate=self.out).returncode, 0)

    def test_parent_and_per_job_metadata(self):
        proposal = {"metadata": {"exporter": "beta"}, "jobs": [
            dict(self.daily, metadata={"description": "keep", "nested": {"tag": "real"}})]}
        self.write(self.proposed, proposal)
        self.write(self.source, {"jobs": [dict(self.daily, metadata={"nested": {"required": 3}}), self.weekly]})
        self.assertEqual(self.gate("--repair-to", self.out).returncode, 1)
        self.assertEqual(self.gate("--preserve-metadata", "--repair-to", self.out).returncode, 0)
        restored = json.loads(self.out.read_bytes())
        self.assertEqual(restored["metadata"], proposal["metadata"])
        self.assertEqual(restored["jobs"][0]["metadata"],
                         {"description": "keep", "nested": {"tag": "real", "required": 3}})
        self.assertEqual(self.gate("--preserve-metadata", candidate=self.out).returncode, 0)

    def test_unknown_jobs_and_operational_fields_refused(self):
        for doc in [{"jobs": [dict(self.daily, id="unrelated")]},
                    {"jobs": [dict(self.daily, action="existing command")]},
                    {"jobs": [self.daily], "other": {"name": "unrelated"}}]:
            self.write(self.proposed, doc)
            self.assertEqual(self.gate("--preserve-metadata", "--repair-to", self.out).returncode, 1)
            self.assertFalse(self.out.exists())

    def test_existing_output_and_aliased_inputs_are_preserved(self):
        self.out.write_bytes(b"unrelated")
        self.assertEqual(self.gate("--repair-to", self.out).returncode, 1)
        self.assertEqual(self.out.read_bytes(), b"unrelated")
        self.assertEqual(self.gate("--repair-to", self.source).returncode, 1)
        alias = self.root / "alias"
        os.link(self.source, alias)
        self.assertEqual(self.gate("--repair-to", alias).returncode, 1)

    def test_bad_source_duplicate_or_disabled_refused_without_output(self):
        for source in ['{"jobs":[],"jobs":[]}', json.dumps({"jobs":[dict(self.weekly, enabled=False)]})]:
            self.source.write_text(source, encoding="utf-8")
            self.write(self.proposed, {"jobs": []})
            self.assertEqual(self.gate("--repair-to", self.out).returncode, 1)
            self.assertFalse(self.out.exists())
