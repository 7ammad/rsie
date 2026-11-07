"""Public intake checks using independent processes and an isolated ledger."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ENGINE = Path(__file__).resolve().parents[1] / "ledger_intake.py"


class IntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ledger = self.root / "ledgers"
        self.good = {"agent_id": "codex", "class": "other", "actual": "sample", "expected": "proof",
                     "severity": 2, "occurred_at": "2026-11-07", "session_id": "fixture"}

    def cli(self, *args, data=None):
        return subprocess.run([sys.executable, "-B", str(ENGINE), "--ledgers", str(self.ledger), *args],
                              input=json.dumps(data), text=True, capture_output=True, timeout=45)

    def rows(self, agent="codex"):
        return [json.loads(line) for line in (self.ledger / (agent+".jsonl")).read_text().splitlines()]

    def test_concurrent_batches_share_one_event(self):
        def submit(i):
            return self.cli("append", data=[self.good, dict(self.good, actual=str(i))])
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(12)))
        self.assertTrue(all(p.returncode == 0 for p in results), [p.stderr for p in results])
        self.assertEqual(len(self.rows()), 13)
        self.assertEqual({r["actual"] for r in self.rows()}, {"sample", *map(str, range(12))})

    def test_partial_harvest_retries_preserve_valid_rows(self):
        inbox = self.root / "rsie/inbox"
        inbox.mkdir(parents=True)
        page = inbox / "pending.md"
        text = "---\nstatus: pending\n---\n```json\n"+json.dumps(self.good)+"\n```\n"
        page.write_text(text+'{"invalid":1}\n')
        def harvest():
            return self.cli("harvest", "--repo", str(self.root))
        self.assertNotEqual(harvest().returncode, 0)
        self.assertEqual(len(self.rows("unknown")), 1)
        self.assertFalse((self.ledger / ".harvested").exists())
        page.write_text(text+json.dumps(dict(self.good, actual="second")))
        self.assertEqual(harvest().returncode, 0)
        self.assertEqual(harvest().returncode, 0)
        self.assertEqual(len(self.rows("unknown")), 2)
        # Simulate interruption after data replacement but before acknowledgment.
        next((self.ledger / ".harvested").iterdir()).unlink()
        self.assertEqual(harvest().returncode, 0)
        self.assertEqual(len(self.rows("unknown")), 2)
