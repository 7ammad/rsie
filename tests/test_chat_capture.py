import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import subprocess

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import chat_capture as capture


class ChatTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.source=Path(tmp.name)/"session.jsonl"
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript(capture.SCHEMA)

    def row(self, day, text, role="user"):
        return (json.dumps({"type":role,"timestamp":f"2026-11-{day:02}T12:00:00Z","sessionId":"session",
                            "message":{"role":role,"content":text}})+"\n").encode()

    def scan(self, day=1):
        return capture.scan_file(self.db,self.source,"claude",f"2026-11-{day:02}")

    def test_partial_write_and_replay(self):
        raw=self.row(7,"No, you missed my request.")
        self.source.write_bytes(raw[:-1])
        self.scan()
        self.assertEqual(self.db.execute("select count(*) from turns").fetchone()[0],0)
        self.source.write_bytes(raw)
        self.scan()
        self.scan()
        self.assertEqual(self.db.execute("select role,cue from turns").fetchall(),[("user","user-correction")])

    def test_bad_record_between_good_turns(self):
        self.source.write_bytes(self.row(3,"Hi")+b"bad json\n"+self.row(4,"I was wrong.","assistant"))
        self.assertTrue(self.scan())
        self.assertEqual(self.db.execute("select count(*) from turns").fetchone()[0],2)
        self.source.write_bytes(self.row(3,"Hi")+self.row(4,"I was wrong.","assistant"))
        self.assertFalse(self.scan())
        self.assertEqual(self.db.execute("select count(*) from turns").fetchone()[0],2)

    def test_backfill_and_earlier_edit(self):
        raw=self.row(1,"abcd")+self.row(6,"f"*200)
        self.source.write_bytes(raw)
        self.scan(5)
        self.scan()
        self.source.write_bytes(raw.replace(b"abcd",b"wxyz"))
        self.scan()
        self.assertEqual(self.db.execute("select digest from turns order by at limit 1").fetchone()[0],
                         hashlib.sha256(b"wxyz").hexdigest())

    def test_non_turn_records_advance_checkpoint_but_bad_turns_do_not(self):
        claude = json.loads(self.row(3, "hello"))
        codex = {"type": "response_item", "timestamp": claude["timestamp"],
                 "payload": {"type": "message", "role": "assistant",
                             "content": [{"type": "output_text", "text": "hello"}]}}
        cases = (
            ("claude", "session.jsonl", claude, (
                "ai-title", "bridge-session", "data-flow-incomplete",
                "data-flow-records", "derived-from", "permission-mode",
            ), {**claude, "message": {"role": "user", "content": None}}),
            ("claude", "subagents/workflows/wf_test/journal.jsonl", claude,
             ("launched", "started", "result", "failed"),
             {**claude, "message": None}),
            ("codex", "rollout-test.jsonl", codex, ("retained_context",),
             {**codex, "payload": {"type": "message", "content": []}}),
        )

        def line(row):
            return (json.dumps(row) + "\n").encode()

        for agent, name, turn, metadata, bad in cases:
            with self.subTest(agent=agent, name=name):
                path = self.source.parent / name
                path.parent.mkdir(parents=True, exist_ok=True)
                raw = b"".join(line({"type": kind}) for kind in metadata) + line(turn)
                path.write_bytes(raw)
                scan = lambda: capture.scan_file(self.db, path, agent, "2026-11-01")
                source = str(path.resolve())
                query = "SELECT offset FROM files WHERE agent=? AND source=?"
                self.assertEqual(scan(), [])
                self.assertEqual(self.db.execute(query, (agent, source)).fetchone(), (len(raw),))
                self.assertEqual(self.db.execute(
                    "SELECT count(*) FROM turns WHERE agent=? AND source=?", (agent, source)
                ).fetchone(), (1,))
                path.write_bytes(raw + line(bad))
                errors = scan()
                self.assertEqual(len(errors), 1)
                self.assertTrue(errors[0].startswith(f"{path.name}@{len(raw)}: invalid message"))
                self.assertEqual(self.db.execute(query, (agent, source)).fetchone(), (0,))

    def test_journal_types_outside_workflow_path_still_fail(self):
        self.source.write_text('{"type":"started"}\n')
        self.assertEqual(len(self.scan()), 1)

    def test_unknown_schema_surfaces_error(self):
        self.source.write_text('{"type":"future-format"}\n')
        self.assertTrue(self.scan())


    def test_source_change_cannot_transfer_correction_to_another_role(self):
        self.source.write_bytes(self.row(2,"same words")+self.row(3,"same words"))
        dbfile=self.source.parent/"index.sqlite"
        db=sqlite3.connect(dbfile)
        db.executescript(capture.SCHEMA)
        capture.scan_file(db,self.source,"claude","2026-11-01")
        db.close()
        script=Path(capture.__file__).with_name("review_turn.py")
        cmd=[sys.executable,"-B",str(script),"--agent","claude","--db",str(dbfile),"--ledgers",str(self.source.parent/"ledger"),
             "--digest",hashlib.sha256(b"same words").hexdigest(),"--actual","observed","--expected","expected",
             "--class","other","--pattern","test","--reviewer","test"]
        self.assertNotEqual(subprocess.run(cmd,capture_output=True).returncode,0)
        self.assertEqual(subprocess.run(cmd+["--locator","0"],capture_output=True).returncode,0)
        self.source.write_bytes(self.row(2,"same words","assistant")+self.row(3,"same words"))
        self.assertNotEqual(subprocess.run(cmd+["--locator","0"],capture_output=True).returncode,0)

    def test_malformed_envelope_keeps_good_neighbors(self):
        self.source.write_bytes(self.row(2,"a")+b'{"type":"user","message":null}\n'+self.row(3,"b"))
        self.assertTrue(self.scan())
        self.assertEqual(self.db.execute("select count(*) from turns").fetchone()[0],2)
