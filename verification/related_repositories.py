"""Real Graph checks for opt-in investigation of related source repositories."""
from pathlib import Path
import tempfile
import unittest

from pangea_agent.agent_io import read_json, write_json
from pangea_agent.cli.adapter_api import bind_action, settle_action
from pangea_agent.cli.public_api import list_runs, run_detail, system_capabilities
from pangea_agent.cli.run_module_analysis import resume_module_analysis, run_module_analysis
from pangea_agent.cli.source_first_api import (
    plan_write, result_write, source_index, source_read, source_search, task_open, work_finish,
)
from pangea_agent.evidence_quotes import FrozenSourceResolver, check_quotes, parse_source_ref
from pangea_agent.graph.result_store import read_result
from pangea_agent.inventory.scope_preview import preview_scope
from pangea_agent.inventory.source_access import SourceAccessError
from pangea_agent.inventory.test_tool_sources import preview_test_tools


class RelatedRepositories(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.put("A/power/main.c", "void stop(void) { emit(CARD_OFF); }")
        self.put("B/log/worker.c", "void collect(void) { watch(CARD_OFF); }")
        self.put("B/other/unused.c", "int unused;")
        self.put("C/power/main.c", "void detach(void) { unbind(CARD_OFF); }")
        self.put("tools/ref/read.c", "int query_status(void);")
        self.put("tools/private/extra.c", "int CARD_OFF;")
        self.put("unselected/src/main.c", "int CARD_OFF;")
        self.request = {
            "data_root": temp.name, "repository": "A", "source_scope": ["power"],
            "expected_scope_revision": preview_scope(temp.name, "A", ["power"])["scope_revision"],
            "target": "卡件下电", "analysis_profile": "behavior-test-v2",
            "analysis_settings": {"scenario": "module-analysis", "mode": "speed"},
            "source_investigation_policy": "repository-local-v1",
        }

    def put(self, relative, text):
        path = self.root / "repositories" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")

    def create(self, **options):
        request = self.root / "request.json"
        write_json(request, {**self.request, **options})
        run_id = run_module_analysis(str(request))["run_id"]
        self.run = self.root / "runs" / run_id
        self.inputs = self.run / "inputs"

    def bind(self, role):
        actions = read_json(self.run / "progress.json")["actions"].values()
        action, = [item for item in actions if item["role"] == role]
        args = (str(self.root), self.run.name, action["action_id"], role + "-worker")
        bind_action(*args)
        return args, task_open(*args)["task"], read_json(Path(action["task_path"]))

    def summaries(self):
        summary, = list_runs(str(self.root))["items"]
        return summary, run_detail(str(self.root), self.run.name)

    def test_only_primary_is_owned_and_related_sources_freeze_on_demand(self):
        tools = [{"repo_id": "tools", "paths": ["ref"]}]
        self.create(related_repositories=["B", "C"], test_tool_sources=tools,
                    expected_test_tool_revision=preview_test_tools(str(self.root), tools)["scope_revision"])
        self.assertIn("related_repositories", system_capabilities(str(self.root))["source_first"]["contract_fields"])
        for summary in self.summaries():
            self.assertEqual(summary["related_repositories"], ["B", "C"])
        planner, task, full = self.bind("planning")
        owned = [{"repo_id": "A", "path": "power/main.c"}]
        self.assertEqual(full["owned_scope_paths"], owned)
        self.assertEqual(task["primary_repository"], "A")
        self.assertEqual(task["related_repositories"], ["B", "C"])
        self.assertEqual(task["test_tool_reference_paths"], [{"repo_id": "tools", "path": "ref/read.c"}])
        self.assertEqual(read_json(self.inputs / "task-contract.json")["related_repositories"], ["B", "C"])
        manifest = read_json(self.inputs / "source-manifest.json")
        investigation = read_json(self.inputs / "source-investigation.json")
        self.assertEqual(manifest["source_scope"], ["power/main.c"])
        self.assertCountEqual([r["repo_id"] for r in manifest["repositories"]], ["A", "tools"])
        self.assertCountEqual([r["repo_id"] for r in investigation["repositories"]], ["A", "B", "C"])
        self.assertFalse((self.inputs / "source/B/log/worker.c").exists())
        self.assertFalse((self.inputs / "source/C/power/main.c").exists())

        handles = ["A:power/main.c:1-1", "B:log/worker.c:1-1", "C:power/main.c:1-1"]
        found = source_search(*planner, query="CARD_OFF")
        self.assertTrue(found["scan_complete"])
        self.assertCountEqual([h["evidence_handle"] for h in found["hits"]], handles)
        self.assertEqual(source_search(*planner, query="CARD_OFF", repo_id="tools")["hits"], [])
        with self.assertRaises(SourceAccessError):
            source_search(*planner, query="CARD_OFF", repo_id="unselected")
        self.assertFalse((self.inputs / "source/B/other/unused.c").exists())
        unit = {"title": "下电", "purpose": "验证日志归属",
                "context_files": ["power/main.c", "B:log/worker.c", "B:other/unused.c"]}
        wrong = plan_write(*planner, expected_revision=0, unit={
            **unit, "owned_files": [{"repo_id": "C", "path": "power/main.c"}],
        })
        self.assertFalse(wrong["diagnostics"]["ready"])
        self.assertIn("file_not_in_frozen_owned_scope",
                      [issue["reason"] for issue in wrong["diagnostics"]["selection_issues"]])
        saved = plan_write(*planner, expected_revision=wrong["revision"],
                           unit={**unit, "unit_id": wrong["unit_id"], "owned_files": owned})
        self.assertTrue(saved["diagnostics"]["ready"])
        work_finish(*planner, revision=saved["revision"])
        settle_action(*planner[:3])
        self.put("B/log/worker.c", "void changed(void) {}")
        worker, task, full = self.bind("analysis")
        self.assertEqual(task["primary_repository"], "A")
        self.assertEqual(task["related_repositories"], ["B", "C"])
        self.assertEqual({r["repo_id"] for r in full["owned_regions"]}, {"A"})
        related_file = {"repo_id": "B", "path": "log/worker.c"}
        self.assertCountEqual(full["context_files"], [*owned, related_file])
        self.assertIn(related_file, full["allowed_paths"])
        self.assertEqual(full["unresolved_context_files"], ["B:other/unused.c"])
        self.assertNotIn({"repo_id": "B", "path": "other/unused.c"}, full["allowed_paths"])
        self.assertFalse((self.inputs / "source/B/other/unused.c").exists())
        found = source_search(*worker, query="CARD_OFF")
        self.assertCountEqual([h["evidence_handle"] for h in found["hits"]], handles)
        hits = source_search(*worker, query="CARD_OFF", repo_id="B")["hits"]
        self.assertEqual([h["evidence_handle"] for h in hits], ["B:log/worker.c:1-1"])
        self.assertIn("watch(CARD_OFF)", source_read(*worker, repo_id="B", path="log/worker.c")["text"])
        self.assertIn("int unused", source_read(*worker, repo_id="B", path="other/unused.c")["text"])
        self.put("B/other/unused.c", "int changed;")
        self.assertIn("int unused", source_read(*worker, repo_id="B", path="other/unused.c")["text"])
        self.assertIn("query_status", source_read(*worker, repo_id="tools", path="ref/read.c")["text"])
        for repo, path in [("tools", "private/extra.c"), ("unselected", "src/main.c")]:
            with self.subTest(repo=repo), self.assertRaises(SourceAccessError):
                source_read(*worker, repo_id=repo, path=path)

        quotes = [{"ref": "A:power/main.c:1", "snippet": "emit(CARD_OFF)"},
                  {"ref": "B:log/worker.c:1", "snippet": "watch(CARD_OFF)"},
                  {"ref": "C:power/main.c:1", "snippet": "unbind(CARD_OFF)"}]
        resolver = FrozenSourceResolver(str(self.root), self.run.name, full)
        self.assertEqual(check_quotes(quotes, resolver), [])
        self.assertTrue(check_quotes([{"ref": quotes[0]["ref"], "snippet": quotes[2]["snippet"]}], resolver))
        body = {
            "format_version": "behavior-test-case-v1", "case_id": "power-log",
            "title": "卡件下电时日志归档", "test_level": "business_blackbox",
            "steps": [{"action": "发起日志收集，受理后对同卡下电", "expected": "卡件下电完成，原任务号下可查到该卡的归档"}],
            "external_observations": [], "source_evidence": [q["ref"] for q in quotes],
            "execution_readiness": "unknown", "readiness_reason": "未查验设备入口", "execution_status": "not_run",
        }
        response = result_write(*worker, expected_revision=0, records=[{"kind": "test_case", "body": body}])
        self.assertFalse([w for w in response.get("warnings", []) if w.get("kind") == "source_fact_hint"])
        self.assertEqual(read_result(task["result_path"]).records[0].body, body)

    def test_cross_repository_risk_reaches_reports_without_new_ownership(self):
        self.put("A/power/main.c", "void stop(void) { wait_empty(card->tx); free_card(card); }")
        self.put("日志 采集/power/main.c", "void export_log(void) { queue_log(card); }")
        self.create(related_repositories=["日志 采集"],
                    analysis_settings={"scenario": "risk-analysis", "mode": "depth"})
        planner, _, _ = self.bind("planning")
        source_search(*planner, query="card")
        track = "concurrency_timing"
        plan = plan_write(*planner, expected_revision=0, unit={
            "title": "卡件下电", "purpose": "核对已受理任务的完成顺序", "risk_track": track,
            "owned_files": [{"repo_id": "A", "path": "power/main.c"}],
            "context_files": ["日志 采集:power/main.c"],
        })
        work_finish(*planner, revision=plan["revision"])
        settle_action(*planner[:3])
        self.put("日志 采集/power/main.c", "void changed(void) {}")
        worker, _, task = self.bind("analysis")
        topology = read_json(Path(next(i["path"] for i in task["inputs"] if i["input_id"] == "track_topology")))
        self.assertEqual([f["repo_id"] for f in topology["files"]], ["A"])
        refs = ["A:power/main.c:1", "日志 采集:power/main.c:1"]
        quotes = [{"ref": refs[0], "snippet": "free_card(card)"}, {"ref": refs[1], "snippet": "queue_log(card)"}]
        self.assertEqual(check_quotes(quotes, FrozenSourceResolver(str(self.root), self.run.name, task)), [])
        check = {
            "format_version": "behavior-check-v2", "track": track, "check_id": "CHK-1",
            "object": "卡件", "hypothesis": "收集任务可能晚于卡件释放", "reasoning": "下电仅显式等待业务队列",
            "sites": refs, "conclusion": "needs_runtime_verification", "evidence_quotes": quotes, "risk_ids": ["R-1"],
        }
        risk = {
            "format_version": "behavior-risk-v3", "track": track, "risk_id": "R-1", "severity": "High",
            "verification_status": "needs_runtime_verification", "title": "日志归档跨越卡件下电",
            "trigger": "收集受理后立即下电", "interleaving_or_path": ["收集入队", "下电释放卡件", "异步归档"],
            "system_result": "归档可能缺失", "external_observation": "按任务号核对归档及原卡事件",
            "runtime_uncertainty": "队列内部是否持有独立副本尚未确认", "exclusion_condition": "收集已复制所需内容",
            "source_evidence": refs, "evidence_quotes": quotes,
            "instrumentation": {"points": [{"id": "P-1", "kind": "race_window_delay", "repo_id": "A",
                "path": "power/main.c", "symbol": "stop", "action": "记录卡件释放时刻", "observe": "与任务完成时间比较"}]},
        }
        written = result_write(*worker, expected_revision=0, records=[
            {"kind": "check", "body": check}, {"kind": "risk", "body": risk},
            {"kind": "summary", "body": "归档时序待核验"},
        ])
        self.assertNotIn("evidence_quote_mismatch", str(written))
        work_finish(*worker, revision=written["revision"])
        settle_action(*worker[:3])
        for name in ("report.md", "report.html"):
            report = (self.run / name).read_text(encoding="utf-8")
            for ref in refs:
                self.assertIn(ref, report)

    def test_repo_names_with_internal_spaces_resolve_exact_quotes(self):
        self.put("日志 采集/log/worker.c", "void collect(void) { watch(CARD_OFF); }")
        self.create(related_repositories=["日志 采集"])
        planner, _, full = self.bind("planning")
        hit, = source_search(*planner, query="CARD_OFF", repo_id="日志 采集")["hits"]
        ref = hit["evidence_handle"]
        self.assertEqual(parse_source_ref(ref), ("日志 采集", "log/worker.c", 1, 1))
        resolver = FrozenSourceResolver(str(self.root), self.run.name, full)
        self.assertEqual(check_quotes([{"ref": ref, "snippet": "watch(CARD_OFF)"}], resolver), [])
        for name in (" B", "B ", "B\nlogs", "B\tlogs"):
            with self.assertRaises(ValueError):
                parse_source_ref(name + ":log/worker.c:1")

    def test_related_file_index_and_missing_or_corrupt_snapshots(self):
        self.create(related_repositories=["B"])
        planner, _, _ = self.bind("planning")
        region = source_index(*planner, repo_id="B", path="log/worker.c")["files"][0]
        text = source_read(*planner, repo_id="B", region_id=region["region_id"])["text"]
        self.assertIn("watch(CARD_OFF)", text)
        (self.inputs / "source/B/log/worker.c").write_text("invalid", encoding="utf-8")
        with self.assertRaisesRegex(SourceAccessError, "已保存补充源码损坏"):
            source_read(*planner, repo_id="B", path="log/worker.c")
        (self.inputs / "source/A/power/main.c").unlink()
        with self.assertRaisesRegex(SourceAccessError, "冻结源码文件不存在：A:power/main.c"):
            source_read(*planner, repo_id="A", path="power/main.c")

    def test_existing_run_does_not_acquire_related_repositories(self):
        self.create()
        frozen = self.inputs / "task-contract.json"
        before = frozen.read_bytes()
        self.assertNotIn("related_repositories", read_json(frozen))
        resume_module_analysis(self.run.name, str(self.root))
        for summary in self.summaries():
            self.assertNotIn("related_repositories", summary)
        self.assertEqual(frozen.read_bytes(), before)
        planner, task, _ = self.bind("planning")
        self.assertNotIn("related_repositories", task)
        self.assertEqual([h["repo_id"] for h in source_search(*planner, query="CARD_OFF")["hits"]], ["A"])
        with self.assertRaises(SourceAccessError):
            source_search(*planner, repo_id="B", query="CARD_OFF")
        with self.assertRaises(SourceAccessError):
            source_read(*planner, repo_id="B", path="log/worker.c")
        with self.assertRaises(ValueError):
            self.create(**read_json(frozen), related_repositories=["B"])
        self.assertEqual(frozen.read_bytes(), before)

    def test_reject_invalid_or_unsupported_selections(self):
        for changes in [
            {"related_repositories": [name]} for name in ("", "A", "../B", "B/log", "missing")
        ] + [
            {"related_repositories": "B"},
            {"related_repositories": ["B", "B"]},
            {"repository": None, "repositories": ["A"], "related_repositories": ["B"]},
            {"source_investigation_policy": None, "related_repositories": ["B"]},
            {"analysis_profile": "behavior-test-v1", "related_repositories": ["B"]},
        ]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.create(**changes)


if __name__ == "__main__":
    unittest.main(verbosity=2)
