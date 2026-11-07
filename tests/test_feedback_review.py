import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chat_capture import SCHEMA, scan_file
import feedback_review as review
import review_index


class FeedbackCapture(unittest.TestCase):
    def test_actual_owner_input_excludes_quoted_instructions(self):
        self.assertEqual(review.owner_input("<realtime_delegation><input>Which draft?</input><transcript_delta>"
                                            "user: wrong answer</transcript_delta></realtime_delegation>"), "Which draft?")
        self.assertEqual(review.owner_input("# Response annotations:\n<response-annotations>"
                                            '[{"text":"wrong","annotation":"use version 2"}]</response-annotations>'
                                            "\n## My request:\n"), "use version 2")
        self.assertEqual(review.owner_input("<heartbeat>you missed my request"), "")

    def test_cookie_header_and_command_variants(self):
        for value in ('Set-Cookie: session=fixture', '{"Cookie": "sid=fixture"}',
                      "curl -bsid=fixture", "curl -b 'sid=fixture'",
                      "curl --cookie=sid=fixture", "curl --cookie 'sid=fixture'"):
            with self.subTest(value=value):
                self.assertIsNotNone(review_index.SECRET.search(value))
        self.assertIsNone(review_index.SECRET.search("git switch -b another-branch"))

    def test_priority_binds_original_answer_and_survives_relocated_transcript(self):
        answer = ("codex", "session", "original", "20", "assistant", "time1", "answer-digest")
        owner = ("codex", "session", "original", "30", "user", "time2", "reply-digest")
        expected = review_index.feedback_key(owner, answer)
        self.assertEqual(expected, review_index.feedback_key(
            (*owner[:2], "resumed", "300", *owner[4:]), (*answer[:2], "resumed", "200", *answer[4:])))
        self.assertNotEqual(expected, review_index.feedback_key(owner, (*answer[:-1], "rewritten-digest")))

    def test_uncued_real_reply_and_separate_shared_reservation(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            index = root / "capture.sqlite"
            source = root / "session.jsonl"
            events = [dict(type="session_meta",payload=dict(source="vscode",id="s"))]
            for i,(role,text) in enumerate([("user","Prepare the report"),("assistant","Here is the attachment"),
                                            ("user","<realtime_delegation><input>The attachment is empty</input><transcript_delta>assistant: Here is the attachment\nuser: The attachment is empty</transcript_delta></realtime_delegation>"), ("user","An unrelated new instruction"),
                                            ("assistant","See https://site.invalid/one?code=sensitive"),
                                            ("user","Expired again"),
                                            ("assistant","Use this RSIE experiment fixture"),
                                            ("user","Can you send the second one?"),
                                            ("assistant","Show the login request"),
                                            ("user",'curl -H "Cookie: sessionid=fixture" https://demo.invalid')]):
                payload = dict(type="message",role=role,content=[dict(type="text",text=text)])
                if role=="assistant":
                    payload["phase"]="final_answer"
                events.append(dict(type="response_item", timestamp=f"2026-11-05T12:00:{i:02}Z",payload=payload))
            source.write_text("".join(json.dumps(e)+"\n" for e in events))
            db=sqlite3.connect(index)
            try:
                db.executescript(SCHEMA)
                self.assertEqual(scan_file(db, source, "codex", "2026-11-01"), [])
                copy = root / "resumed.jsonl"
                copy.write_text(source.read_text())
                self.assertEqual(scan_file(db, copy, "codex", "2026-11-01"), [])
                experiment = root / "experiment.jsonl"
                experiment.write_text(source.read_text().replace('"id": "s"', '"id": "trial", "cwd": "/tmp/rsie-intake"'))
                self.assertEqual(scan_file(db, experiment, "codex", "2026-11-01"), [])
            finally:
                db.close()
            def fake(binary,model,prompt,schema):
                items=json.loads(prompt.split("\n",1)[1])
                self.assertEqual([(i["previous"], i["owner"]) for i in items], [("","An unrelated new instruction"), ("Here is the attachment","The attachment is empty"), ("","Prepare the report")])
                return {"labels":[dict(id=i["id"],label="correction" if i["previous"] else "other",reason="checked")
                                  for i in items]}, {"input_tokens":10},""
            with patch.object(review,"structured_call",fake):
                result=review.run_feedback(index,root/"state",sys.executable)
                self.assertEqual((result["reviewed"],result["correction_candidates"]),(3,1))
                self.assertEqual(review.run_feedback(index,root/"state",sys.executable),"Daily call limit reached")
            db=sqlite3.connect(root/"state"/"review.sqlite")
            try:
                prior,digest=db.execute("SELECT prior,digest FROM feedback_cases WHERE label='correction'").fetchone()
                self.assertEqual(json.loads(prior)[4],"assistant")
                self.assertEqual(digest,hashlib.sha256(events[3]["payload"]["content"][0]["text"].encode()).hexdigest())
            finally:
                db.close()
