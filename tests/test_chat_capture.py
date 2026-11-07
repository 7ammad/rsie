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
