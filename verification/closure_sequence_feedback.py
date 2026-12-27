"""Bound worker receives the same missing coordinates before Graph settlement."""

import json
from pathlib import Path
import tempfile
import unittest

from pangea_agent.agent_io import write_json
from pangea_agent.cli.source_first_api import (
    result_read, result_write, validate_source_first_result, work_finish,
)
from pangea_agent.graph.result_store import initialize_result
from pangea_agent.graph.workflow_store import save_progress
from pangea_agent.models.analysis import ActionState, WorkflowProgress
from pangea_agent.models.source_first import SourceBinding


def flow(status="ready", operands=2, supersedes=None):
    return {"kind": "flow", "supersedes": supersedes or [], "body": {
        "format_version": "behavior-flow-v1",
        "nodes": [{"id": "in", "kind": "entry", "label": "输入"},
                  {"id": "out", "kind": "exit", "label": "输出"}],
        "edges": [{"source_step_key": "in", "target_step_key": "out"}],
        "paths": [{"path_id": "p", "node_ids": ["in", "out"]}],
        "sequence": {"status": status, "fragments": [{"operands": [{}] * operands}]},
    }}


class ClosureFeedback(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        run = "test-run"
        self.unit = "unit-0002"
        self.action = f"{run}:closure:{self.unit}"
        self.args = str(root), run, self.action, "original-worker"
        folder = root / "runs" / run
        folder.mkdir(parents=True)
        self.task_path = folder / "task.json"
        self.path = folder / "notes.json"
        self.task = {
            "task_type": "source_first_closure", "workflow_version": "source-first-v1",
            "unit_id": self.unit, "action_id": self.action, "run_id": run,
            "base_revision": 1, "result_path": str(self.path),
            "record_contracts": {"sequence_review": "sequence-path-review-v1"},
        }
        write_json(self.task_path, self.task)
        action = ActionState(action_id=self.action, action="continue_agent", role="closure",
                             stage="targeted_closure", task_path=str(self.task_path),
                             task_id=self.args[-1], status="dispatched")
        save_progress({"data_root": str(root), "run_id": run},
                      WorkflowProgress(run_id=run, actions={self.action: action}))
        initialize_result(self.path, SourceBinding(data_root=str(root), run_id=run,
                                                 action_id=self.action, task_id=self.args[-1]))
        result_write(*self.args, expected_revision=0, records=[flow()])  # inherited

    def note(self, record_id, *fields, version=None):
        return {"kind": "note", "body": {
            "format_version": "sequence-path-review-v1",
            "version_set_id": version or self.action, "unit_id": self.unit,
            "record_id": record_id, "checks": [{"field": f, "basis": "a.c:7 输入后返回"}
                                               for f in fields],
        }}

    def test_latest_active_flow_only_and_repair_in_original_session(self):
        old = result_write(*self.args, expected_revision=1, records=[flow()])["record_ids"][0]
        current = result_write(*self.args, expected_revision=2,
                               records=[flow("partial"), flow(supersedes=[old])])["record_ids"][1]
        first, second = [f"sequence.fragments[0].operands[{i}]" for i in range(2)]
        result_write(*self.args, expected_revision=3, records=[
            self.note(current, "paths[0]", first),
            self.note(current, second, version="comparison"),
            self.note(old, second),
        ])
        finished = work_finish(*self.args, revision=4)
        self.assertTrue(finished["complete"])  # declaration only
        self.assertEqual(finished.get("status"), "incomplete")
        validation = validate_source_first_result(*self.args)
        self.assertEqual(finished["validation"]["reason"], validation["reason"])
        expected = {"format_version": "sequence-path-review-v1",
                    "version_set_id": self.action, "unit_id": self.unit,
                    "missing_count": 1, "missing": [{"record_id": current, "field": second}],
                    "truncated": False}
        self.assertEqual(finished["validation"]["sequence_review"], expected)
        saved = self.path.read_bytes()
        for view in ("compact", "legacy"):
            self.assertEqual(result_read(*self.args, view=view)["sequence_review"], expected)
            self.assertNotIn("sequence_review", result_read(*self.args, view=view, record_id=old))
        self.assertEqual(self.path.read_bytes(), saved)
        result_write(*self.args, expected_revision=finished["revision"],
                     records=[self.note(current, second)])
        self.assertNotIn("sequence_review", result_read(*self.args, view="compact"))
        fixed = work_finish(*self.args, revision=6)
        self.assertEqual(fixed["status"], "valid")
        self.assertEqual(fixed["validation"]["status"], "valid")
        self.assertNotIn("sequence_review", fixed["validation"])
        self.assertEqual(validate_source_first_result(*self.args)["status"], "valid")

    def test_many_missing_fields_do_not_break_compact_paging(self):
        result_write(*self.args, expected_revision=1, records=[flow(operands=400)])
        finished = work_finish(*self.args, revision=2)
        self.assertEqual(finished.get("status"), "incomplete")
        hint = finished["validation"]["sequence_review"]
        self.assertTrue(hint["truncated"])
        self.assertEqual(hint["missing_count"], 401)
        self.assertLessEqual(len(hint["missing"]), 24)
        for budget in (1000, 4096):
            pages = []
            token = None
            while True:
                page = result_read(*self.args, view="compact", max_chars=budget, page_token=token)
                self.assertLessEqual(len(json.dumps(page, ensure_ascii=False, separators=(",", ":"))), budget)
                pages.append(page)
                token = page["next_page_token"]
                if not token:
                    break
                self.assertLess(len(pages), 40)
            if budget == 4096:
                self.assertEqual(pages[0]["sequence_review"], hint)
            self.assertTrue(all("sequence_review" not in p for p in pages[1:]))

    def test_legacy_task_does_not_acquire_new_obligations(self):
        self.task["record_contracts"] = {}
        write_json(self.task_path, self.task)
        result_write(*self.args, expected_revision=1, records=[flow()])
        self.assertNotIn("sequence_review", result_read(*self.args, view="compact"))
        self.assertNotIn("validation", work_finish(*self.args, revision=2))
        self.assertEqual(validate_source_first_result(*self.args)["status"], "valid")

    def test_risk_closure_reuses_validation_and_keeps_warnings(self):
        from unittest.mock import patch
        self.task["record_contracts"]["check"] = "behavior-check-v2"
        write_json(self.task_path, self.task)
        result_write(*self.args, expected_revision=1, records=[flow()])
        with patch("pangea_agent.cli.source_first_api.validate_source_first_result",
                   wraps=validate_source_first_result) as validate:
            receipt = work_finish(*self.args, revision=2)
        validate.assert_called_once()
        self.assertEqual(receipt["status"], "incomplete")
        self.assertEqual(receipt["warnings"], receipt["validation"]["warnings"])
        self.assertEqual(receipt["validation"]["sequence_review"]["missing_count"], 3)

    def test_replayed_old_finish_never_receives_new_revision_diagnostics(self):
        result_write(*self.args, expected_revision=1, records=[flow("partial")])
        saved = work_finish(*self.args, revision=2, request_id="first")
        self.assertEqual(saved["status"], "valid")
        self.assertEqual(work_finish(*self.args, revision=2, request_id="first"), saved)
        result_write(*self.args, expected_revision=3, records=[flow()])
        self.assertEqual(work_finish(*self.args, revision=4)["status"], "incomplete")
        replay = work_finish(*self.args, revision=2, request_id="first")
        self.assertTrue(replay["replayed"])
        self.assertEqual((replay["revision"], replay["current_revision"]), (3, 5))
        self.assertNotIn("validation", replay)


if __name__ == "__main__":
    unittest.main()
