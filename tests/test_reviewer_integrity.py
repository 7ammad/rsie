import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import behavior_review
import review_index
from chat_capture import SCHEMA, scan_file


class ReviewerIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.index = self.root / "index.sqlite"
        self.source = self.root / "session.jsonl"

    def index_rows(self, messages):
        with self.source.open("w", encoding="utf-8") as log:
            for i, (role, text, phase) in enumerate(messages):
                data = dict(type="message", role=role, content=text, phase=phase)
                log.write(json.dumps(dict(type="response_item", timestamp=f"2026-11-07T00:00:{i:02}Z",
                                          payload=data)) + "\n")
        with closing(sqlite3.connect(self.index)) as db:
            db.executescript(SCHEMA)
            self.assertEqual(scan_file(db, self.source, "codex", "2026-11-01"), [])

    def test_curl_attached_credentials_skip_entire_exchange(self):
        for flag in ("-u", "-U"):
            self.index_rows([("user", "Example: curl " + flag + "alice:fixture https://example.invalid", None),
                             ("assistant", "Response", "final_answer")])
            self.assertEqual(review_index.select_cases(self.index, set(), 3), ([], {}))

    def test_phase_rewrite_invalidates_cache_and_append_reuses_previous_envelopes(self):
        messages = [("user", "Go", None), ("assistant", "Done", "commentary")]
        self.index_rows(messages)
        with closing(sqlite3.connect(":memory:")) as cache:
            self.assertFalse(review_index.select_cases(self.index, set(), 3, cache)[0])
            messages[-1] = ("assistant", "Done", "final_answer")
            self.index_rows(messages)
            cases, _ = review_index.select_cases(self.index, set(), 3, cache)
            self.assertEqual(len(cases), 1)
            messages.extend([("user", "Next", None), ("assistant", "Next done", "final_answer")])
            self.index_rows(messages)
            with patch.object(review_index, "final_response", wraps=review_index.final_response) as probe:
                packets, _ = review_index.select_cases(self.index, {cases[0]["id"]}, 1, cache)
            self.assertEqual([c["request"] for c in packets], ["Next"])
            self.assertEqual(len({call.args[0][3] for call in probe.call_args_list}), 1)
            self.assertEqual(cache.execute("SELECT count(*) FROM phase_cache").fetchone()[0], 2)

    def test_intermediate_amendment_survives_later_edits(self):
        messages = []
        for request in ("Write this in English", "Change it to French", "Shorten the title", "Now publish"):
            messages.extend([("user", request, None), ("assistant", "Acknowledged", "final_answer")])
        self.index_rows(messages)
        packets, pointers = review_index.select_cases(self.index, set(), 3)
        latest = next(c for c in packets if c["request"] == "Now publish")
        self.assertIn("Change it to French", latest["evidence"])
        self.assertEqual(sum(row["role"] == "user" for row in pointers[latest["id"]]), 4)

    def test_one_owner_outcome_slot_with_source_provenance_and_no_old_history(self):
        def write_transcript(followup, source="vscode", cwd="/tmp/ordinary", answer="Separate these three permissions.",
                             first="x" * 25000, request="Suggest the next decision"):
            messages = [
                ("user", first), ("assistant", "Earlier work"),
                ("user", request), ("assistant", answer),
                ("user", followup),
            ]
            events = [dict(type="session_meta", payload=dict(source=source, id="ordinary", cwd=cwd))]
            for i, (role, text) in enumerate(messages):
                payload = dict(type="message", role=role, content=text)
                if role == "assistant":
                    payload["phase"] = "final_answer"
                events.append(dict(type="response_item", timestamp=f"2026-11-07T00:00:0{i}Z", payload=payload))
            self.source.write_text("".join(json.dumps(e) + "\n" for e in events))
            with closing(sqlite3.connect(self.index)) as db:
                db.executescript(SCHEMA)
                self.assertEqual(scan_file(db, self.source, "codex", "2026-11-01"), [])

        confirmation = "OK approved. Save those boundaries."
        write_transcript(confirmation)
        packets, pointers = review_index.select_cases(self.index, set(), 3)
        case, = packets
        self.assertTrue(case["id"].startswith("outcome-"))
        self.assertIn(confirmation, case["evidence"])
        self.assertNotIn("xxxxxxxxxx", case["evidence"])
        self.assertEqual([r["role"] for r in pointers[case["id"]]], ["user", "assistant", "user"])
        self.assertEqual(review_index.select_cases(self.index, {case["id"]}, 3), ([], {}))
        write_transcript(confirmation, request="Suggest a different decision")
        updated, _ = review_index.select_cases(self.index, {case["id"]}, 3)
        self.assertEqual(len(updated), 1)
        self.assertNotEqual(updated[0]["id"], case["id"])
        write_transcript(confirmation, first="Preserve the rollback script.")
        rich, _ = review_index.select_cases(self.index, set(), 1)
        self.assertIn("Preserve the rollback script.", rich[0]["evidence"])
        write_transcript(confirmation, request="\x01" * 2200, answer="\x01" * 1200)
        self.assertTrue(all(review_index.packet_fits([c]) for c in review_index.select_cases(self.index, set(), 3)[0]))
        write_transcript(confirmation, answer="X" * 610 + " RSIE " + "Y" * 610)
        self.assertFalse(review_index.select_cases(self.index, set(), 3)[0])
        for feedback, source, cwd in [
                ("Proceed with the plan.", "vscode", "/tmp/ordinary"),
                (confirmation + " Cookie: sid=fixture", "vscode", "/tmp/ordinary"),
                ("<quoted>" + confirmation, "vscode", "/tmp/ordinary"),
                (confirmation, "exec", "/tmp/ordinary"),
                (confirmation, "vscode", "/tmp/rsie-eval")]:
            with self.subTest(feedback=feedback, source=source, cwd=cwd):
                write_transcript(feedback, source, cwd)
                self.assertFalse(review_index.select_cases(self.index, set(), 3)[0])

    def test_invalid_receipts_cannot_satisfy_review(self):
        cases = [dict(id="c", request="request", response="response", evidence="")]
        policy = self.root / "policy"
        policy.write_text("fixture", encoding="utf-8")
        model = "fixture"
        digest = hashlib.sha256(json.dumps([model, "fixture", cases], sort_keys=True).encode()).hexdigest()
        out = self.root / "receipts"
        out.mkdir()
        path = out / (digest + ".json")
        receipt = dict(packet_sha256=digest, policy_sha256=hashlib.sha256(b"fixture").hexdigest(),
                       at="2026-11-07T12:00:00+00:00", model=model,
                       candidates=[dict(id="c", label="none", reason="fixture", action="")],
                       usage=dict(input_tokens=12, output_tokens=4))
        with patch.object(behavior_review.shutil, "which", return_value=None):
            path.write_text(json.dumps(receipt))
            self.assertEqual(behavior_review.review(cases, out, model, policy), path)
            for change in (dict(policy_sha256="different"), dict(at="invalid"), dict(at=None),
                           dict(usage={"input_tokens": 1}), dict(usage={"input_tokens": -1, "output_tokens": 1}),
                           dict(usage={"input_tokens": True, "output_tokens": 1})):
                with self.subTest(change=change):
                    path.write_text(json.dumps({**receipt, **change}))
                    with self.assertRaisesRegex(RuntimeError, "Codex CLI missing"):
                        behavior_review.review(cases, out, model, policy)

    def test_non_http_credentials_withhold_current_and_following_messages(self):
        for uri in ("postgresql://alice:fixture@db.example/app", "redis://:fixture@cache.example/1",
                    "mongodb+srv://alice:fixture@db.example/app"):
            with self.subTest(uri=uri):
                self.index_rows([("user", uri, None), ("assistant", "Done", "final_answer")])
                self.assertEqual(review_index.select_cases(self.index, set(), 3), ([], {}))
                self.index_rows([("user", "Report?", None), ("assistant", "Done", "final_answer"),
                                 ("user", uri, None)])
                self.assertEqual(review_index.select_cases(self.index, set(), 3), ([], {}))

    def test_uncued_followup_changes_identity_and_is_preserved(self):
        rows = [("user", "Send the report", None), ("assistant", "The attachment is ready", "final_answer")]
        self.index_rows(rows)
        cases, _ = review_index.select_cases(self.index, set(), 3)
        self.index_rows(rows + [("user", "The attachment is empty", None)])
        new, pointers = review_index.select_cases(self.index, {cases[0]["id"]}, 3)
        self.assertEqual(len(new), 1)
        self.assertEqual(new[0]["evidence"], "The attachment is empty")
        self.assertEqual(pointers[new[0]["id"]][-1]["role"], "user")

    def test_failure_window_uses_instant_not_date_text(self):
        state = self.root / "worker"
        self.index_rows([("user", "Check", None), ("assistant", "Done", "final_answer")])
        with patch.object(review_index, "review", side_effect=RuntimeError("fixture refusal")) as runner:
            with self.assertRaisesRegex(RuntimeError, "fixture refusal"):
                review_index.run(self.index, state, 4, "fixture")
            with closing(sqlite3.connect(state / "review.sqlite")) as db, db:
                db.execute("UPDATE failures SET at = strftime('%Y-%m-%dT%H:%M:%f+00:00','now','-3 days','+1 minute')")
            self.assertEqual(review_index.run(self.index, state, 4, "fixture"), "No eligible exchange")
            with closing(sqlite3.connect(state / "review.sqlite")) as db, db:
                db.execute("UPDATE failures SET at = strftime('%Y-%m-%dT%H:%M:%f+00:00','now','-3 days','-1 minute')")
            with self.assertRaisesRegex(RuntimeError, "fixture refusal"):
                review_index.run(self.index, state, 4, "fixture")
            self.assertEqual(runner.call_count, 2)

    def test_daily_review_uses_exact_executable_or_fails_closed(self):
        import daily_review
        import os
        import subprocess
        self.index_rows([("user", "Check", None), ("assistant", "Done", "final_answer")])
        binary = self.root / "alternate-reviewer.exe"
        binary.write_bytes(b"fake executable for intercepted call")
        binary.chmod(0o700)
        config_path = self.root / "review-config.json"
        config_path.write_text(json.dumps(dict(index=str(self.index), state=str(self.root / "state"), codex=str(binary))))
        def fake_subprocess(argv, **kwargs):
            self.assertEqual(argv[0], str(binary))
            cases = json.loads(kwargs["input"].split("\n\n")[-1])
            result = [dict(id=case["id"], label="none", reason="fixture", action="") for case in cases]
            Path(argv[argv.index("-o") + 1]).write_text(json.dumps(dict(cases=result)))
            stdout = json.dumps(dict(type="turn.completed", usage=dict(input_tokens=10, output_tokens=2)))
            return subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr="")
        with (patch.object(daily_review, "__file__", str(self.root / "daily_review.py")),
              # Never read the real ~/.rsie: a reviewed fix there would start a trial inside this test.
              patch.object(daily_review.Path, "home", return_value=self.root / "home"),
              patch.dict(os.environ), patch.object(daily_review, "reconcile", return_value=[]),
              patch.object(behavior_review.shutil, "which", side_effect=AssertionError("unexpected PATH lookup")),
              patch.object(behavior_review.subprocess, "run", side_effect=fake_subprocess) as runner):
            self.assertEqual(daily_review.main(), 0)
            binary.unlink()
            with self.assertRaisesRegex(RuntimeError, "Configured Codex executable is unavailable"):
                daily_review.main()
            self.assertEqual(runner.call_count, 1)
