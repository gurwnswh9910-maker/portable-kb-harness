"""Offline checks for the public harness. All inputs are synthetic."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import focused_review
import freshness_check
import kb_hooks
import multi_agent_intake
import warehouse
import warehouse_worker


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        kb_hooks.initialize_database(self.db)
        warehouse.migrate(self.db)

    def add_turn(self, name, status="pending", retry_at=0):
        self.db.execute(
            "INSERT INTO turns(session,turn,prompt,status,created,updated,next_retry_at) "
            "VALUES('example',?,?,?,1,1,?)", (name, name, status, retry_at)
        )

    def test_long_job_path_and_failed_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / ("j" * max(1, 204 - len(tmp)))
            target = folder / "artifact-decisions.json"
            kb_hooks.write_json(target, {"done": True})
            with self.assertRaises(TypeError):
                kb_hooks.write_json(target, {"bad": object()})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"done": True})
            self.assertEqual(list(folder.iterdir()), [target])

    def test_retry_age_and_limits(self):
        self.add_turn("new")
        for i in range(3):
            self.add_turn(str(i), "exploded", 100)

        def pick(now, priority=900, limit=16):
            batch, _ = warehouse.choose_batch(
                self.db, max_turns=limit, now_ts=now, retry_priority_after=priority
            )
            return [item["turn"] for item in batch]

        self.assertEqual(pick(999), ["new"])
        self.assertEqual(pick(1000), ["0", "1"])
        self.assertEqual(pick(1000, limit=1), ["0"])
        self.assertEqual(pick(1000, priority=None), ["new"])
        self.assertEqual(pick(99, priority=0), ["new"])

    def test_split_retains_turns_and_attempts(self):
        for name in ("first", "second"):
            self.add_turn(name)
        batch, _ = warehouse.choose_batch(self.db)
        self.db.execute(
            "INSERT INTO jobs(id,session,status,started,attempts,batch) "
            "VALUES('original','example','running',1,1,?)", (json.dumps(batch),)
        )
        self.db.execute("UPDATE turns SET job_id='original',status='reviewing'")
        self.assertTrue(warehouse.split_timeout(self.db, "original"))
        children = self.db.execute(
            "SELECT attempts,batch FROM jobs WHERE parent_job='original' AND status='queued'"
        ).fetchall()
        self.assertEqual([row["attempts"] for row in children], [1, 1])
        self.assertCountEqual([json.loads(r["batch"])[0]["turn"] for r in children],
                              ["first", "second"])
        self.assertEqual(self.db.execute(
            "SELECT COUNT(DISTINCT job_id) FROM turns WHERE status='queued'"
        ).fetchone()[0], 2)

    def test_freshness_includes_queued_and_failed(self):
        for name in ("queued", "failed", "completed"):
            self.add_turn(name, name)
        with tempfile.TemporaryDirectory() as root:
            alert = freshness_check.check_freshness(root, {}, self.db, max_ms=0)
        self.assertIn("큐 2", alert)

    @patch("warehouse_worker.time.monotonic", return_value=100)
    def test_review_deadlines(self, clock):
        self.assertEqual(warehouse_worker.review_budget({}), 600)
        self.assertEqual(warehouse_worker.review_budget({"timeout": 420}), 420)
        self.assertEqual(warehouse_worker.review_budget({"timeout": 1000}), 600)
        self.assertEqual(warehouse_worker.review_budget({}, 155), 55)
        self.assertEqual(warehouse_worker.review_budget({}, 95), 0)

    def test_duplicate_headings(self):
        body = "# Topic\n## Red\n### Notes\nA\n## Blue\n### Notes\nB\n"
        op = dict(op="append_to_section", heading="Notes", text="C")
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            focused_review.apply_ops(body, [op], "")
        op["heading"] = "Blue > Notes"
        result, _ = focused_review.apply_ops(body, [op], "")
        self.assertEqual(result, body.rstrip() + "\n\nC\n")

    def test_report_limit(self):
        schema = kb_hooks.schema()["properties"]["evidence"]
        self.assertEqual(schema["maxItems"], 12)
        report = dict(status="no_change", summary="Review", important=False,
                      sources=[], conflicts=[], edits=[], evidence=[{}] * 13)
        with self.assertRaisesRegex(ValueError, "at most 12"):
            kb_hooks.validate_report(report, Path.cwd(), "knowledge_base", {})

    def test_followup_and_final_answer(self):
        events = [
            {"type": "user", "uuid": "one", "message": {"content": "Task"}},
            {"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Working"},
                {"type": "tool_use", "name": "Read", "input": {}}
            ]}},
            {"type": "user", "uuid": "two", "message": {"content": "Clarification"}},
            {"type": "assistant", "message": {"stop_reason": "end_turn",
                "content": [{"type": "text", "text": "Done"}]}},
            {"type": "system", "subtype": "turn_duration"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sample.jsonl"
            source.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf8")
            turns, _ = multi_agent_intake.scan_claude(source)
        self.assertEqual(len(turns), 1)
        self.assertIn("Clarification", turns[0]["prompt"])
        self.assertTrue(multi_agent_intake._claude_answer(turns[0]).startswith("Done"))
