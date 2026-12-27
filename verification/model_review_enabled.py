"""Opt-in review through genuine graph scheduling and version-bound CLI operations."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import observability_recovery as recovery
from pangea_agent.agent_io import read_json
from pangea_agent.cli.adapter_api import next_actions, settle_action
from pangea_agent.cli.public_api import resume_run, system_capabilities
from pangea_agent.cli.source_first_api import comparison_finding_write, comparison_read, review_decide, result_write, work_finish
from pangea_agent.graph.result_store import ResultStoreError
from pangea_agent.models.contract import TaskContract


class EnabledReview(unittest.TestCase):
    def setUp(self):
        self.h = h = recovery.RecoveryChecks()
        h.setUp(review=True)
        self.addCleanup(h.doCleanups)
        self.args = str(h.root), h.run_id
        for a in h.analysis:
            h.write(a, h.bind(a))

    def pending(self, stage):
        data = next_actions(*self.args)
        self.assertEqual(data["review_policy"], "enabled")
        self.assertEqual([a["stage"] for a in data["actions"]], [stage])
        return data["actions"][0]["action_id"]

    def test_explicit_consent_only(self):
        self.assertIn("enabled", system_capabilities(self.args[0])["source_first"]["review_policies"])
        request = read_json(self.h.root / "request.json")
        for mode, policy in [("speed", "enabled"), ("depth", True), ("depth", "on"), ("depth", None)]:
            request["analysis_settings"].update(mode=mode, review_policy=policy)
            with self.assertRaises(ValueError):
                TaskContract.model_validate(request)

    def compare(self, disposition):
        h = self.h
        blind = self.pending("independent_review")
        self.assertNotIn("version_set_id", h.task(blind))
        worker = h.bind(blind, "reviewer")
        with self.assertRaisesRegex(ResultStoreError, "comparison_review"):
            comparison_read(*self.args, blind, worker, version_set_id="not-visible")
        resume_run(*self.args, host_quiescent=True)
        self.assertEqual(self.pending("independent_review"), blind)
        h.bind(blind, worker)
        h.write(blind, worker)
        comp = self.pending("comparison_review")
        self.assertEqual(h.progress()["actions"][comp]["task_id"], worker)
        h.bind(comp, worker)
        args = *self.args, comp, worker
        version = h.task(comp)["version_set_id"]
        with self.assertRaisesRegex(ResultStoreError, "version_set_id"):
            comparison_read(*args, version_set_id=version + "-stale")
        self.assertTrue(comparison_read(*args, version_set_id=version))
        finding = disposition == "finding"
        if finding:
            written = comparison_finding_write(*args, expected_revision=0, unit_ids=[h.task(h.analysis[0])["unit_id"]],
                finding={"summary": "Test correction", "body": "Bound to the first unit"})
        else:
            written = result_write(*args, expected_revision=0,
                                   records=[{"kind": "note", "body": "Comparison test evidence"}])
        decision = review_decide(*args, expected_revision=written["revision"], decision={
            "version_set_id": version, "disposition": disposition, "summary": "Fixture disposition",
            "correction_record_ids": written["record_ids"] if finding else [],
        })
        work_finish(*args, revision=decision["revision"])
        settle_action(*self.args, comp)
        for a in (blind, comp):
            self.assertEqual(h.progress()["actions"][a]["status"], "accepted")

    def test_resume_distinguishes_a_rejected_declaration_from_a_new_delivery(self):
        self.compare("finding")
        closure = self.pending("targeted_closure")
        h = self.h
        task = h.task(closure)
        worker = h.bind(closure, h.progress()["actions"][closure]["task_id"])
        binding = *self.args, closure, worker
        work_finish(*binding, revision=task["base_revision"])
        settle_action(*self.args, closure)
        rejected = h.progress()["actions"][closure]
        self.assertEqual(rejected["incomplete_attempts"], 1)
        self.assertTrue(rejected["pending_repair"]["result_sha256"])
        for stage in ("paused", "dispatched"):
            # The original result was declared complete, but Graph rejected it.
            # A break before a new write must not charge another rejection.
            h.bind(closure, worker)
            if stage == "paused":
                recovery.execution_event(*binding, "paused", "waiting for repair")
            self.assertTrue(resume_run(*self.args)["requires_host_quiescence"])
            resume_run(*self.args, host_quiescent=True)
            self.assertEqual(self.pending("targeted_closure"), closure)
            action = h.progress()["actions"][closure]
            self.assertEqual(action["incomplete_history"], rejected["incomplete_history"])
            self.assertEqual(action["pending_repair"], rejected["pending_repair"])
            self.assertEqual(action["repair_status"], "required")
            self.assertFalse(action["attention_required"])
            self.assertFalse((h.run / "report-complete.json").exists())
        # The worker did write a new declaration just before a crash. It must
        # now settle exactly once, even though pending_repair is still present.
        h.write(closure, h.bind(closure, worker), settle=False)
        resume_run(*self.args, host_quiescent=True)
        action = h.progress()["actions"][closure]
        self.assertEqual(action["status"], "accepted")
        self.assertEqual(action["incomplete_attempts"], 1)
        self.assertEqual(read_json(h.run / "report-complete.json")["quality_status"], "UNRESOLVED")

    def test_blind_resume_then_version_bound_pass(self):
        self.compare("pass")
        report = read_json(self.h.run / "report-complete.json")
        self.assertEqual((report["review_policy"], report["quality_status"]), ("enabled", "PASS"))

    def test_finding_goes_back_to_original_worker_without_manufacturing_pass(self):
        self.compare("finding")
        closure = self.pending("targeted_closure")
        h = self.h
        original = h.progress()["actions"][h.analysis[0]]
        self.assertEqual(h.progress()["actions"][closure]["task_id"], original["task_id"])
        h.write(closure, h.bind(closure, original["task_id"]))
        self.assertEqual(read_json(h.run / "report-complete.json")["quality_status"], "UNRESOLVED")


if __name__ == "__main__":
    unittest.main()
