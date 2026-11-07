import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes_mutations import import_mutations


class MutationIntake(unittest.TestCase):
    def test_replay_invalid_peer_and_changed_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, index = Path(tmp) / "ledger.jsonl", Path(tmp) / "index.sqlite"
            row = dict(id="a", ts="2026-11-01T11:45:00Z", actor="curator", action="patch",
                       skill="sample", before=[], after=[], evidence=dict(session_id="h"))
            source.write_text(json.dumps(row) + "\n{broken\n" + json.dumps(dict(row, id="b")))
            counts, errors = import_mutations(source, index)
            self.assertEqual((counts["inserted"], len(errors)), (2, 1))
            source.write_text(json.dumps(dict(row, skill="changed")) + "\n" + json.dumps(dict(row, id="b")))
            counts, errors = import_mutations(source, index)
            self.assertEqual((counts["unchanged"], len(errors)), (1, 1))
            db = sqlite3.connect(index)
            try:
                loc = db.execute("SELECT offset FROM hermes_mutations WHERE id='b'").fetchone()[0]
                self.assertEqual(json.loads(source.read_bytes()[loc:])["id"], "b")
                with source.open("ab") as file:
                    file.write(b'\n{"id":')
                counts, errors = import_mutations(source, index)
                self.assertEqual((counts["pending"], len(errors)), (1, 1))
                self.assertEqual(db.execute("SELECT actor,skill,session FROM hermes_mutations WHERE id='a'").fetchone(),
                                 ("curator","sample","h"))
            finally:
                db.close()
