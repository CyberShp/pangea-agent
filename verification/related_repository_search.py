"""Exercise repository-local search scheduling through the bound source tool."""
from pathlib import Path
import tempfile
import unittest

from pangea_agent.agent_io import write_json
from pangea_agent.cli.adapter_api import bind_action
from pangea_agent.cli.run_module_analysis import run_module_analysis
from pangea_agent.cli.source_first_api import source_index, source_search
from pangea_agent.inventory.repository_source import SCAN_FILES
from pangea_agent.inventory.source_access import SourceAccessError


class RelatedRepositorySearch(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for repo, count in (("A", 7), ("B", 5)):
            lines = [f"void on_{i}(void) {{ watch(CARD_OFF); }}" for i in range(count)]
            self.put(f"{repo}/src/worker.c", "\n".join(lines).encode())

    def put(self, relative, content):
        path = self.root / "repositories" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def create(self, **options):
        request = self.root / "request.json"
        write_json(request, {
            "data_root": str(self.root), "repository": "A", "source_scope": ["src"],
            "target": "卡件下电", "analysis_profile": "behavior-test-v2",
            "analysis_settings": {"scenario": "module-analysis", "mode": "speed"},
            "source_investigation_policy": "repository-local-v1", **options,
        })
        run = run_module_analysis(str(request))
        binding = (str(self.root), run["run_id"], run["agent_actions"][0]["action_id"], "planner")
        bind_action(*binding)
        return binding

    def pages(self, binding, view, **options):
        key = "page_token" if view == "compact" else "cursor"
        token = None
        pages = []
        while True:
            page = source_search(*binding, query="CARD_OFF", view=view, **options, **{key: token})
            if view == "compact":
                self.assertIsNone(page["item_fragment"])
                page["hits"] = [i["value"] for i in page["items"] if i["item_type"] == "hit"]
            pages.append(page)
            token = page["next_" + key]
            if not token:
                break
            self.assertLess(len(pages), 50, "search cursor did not advance")
        self.assertTrue(pages[-1]["scan_complete"])
        return pages

    def test_compact_batch_continuation_can_change_output_budget_only(self):
        from pangea_agent.inventory.planning_io import read_batch
        binding = self.create(related_repositories=["B"])
        ref = self.pages(binding, "compact")
        expected = [hit for p in ref for hit in p["hits"]]
        req = {"operation": "source-search", "query": "CARD_OFF", "view": "compact", "max_chars": 2250}
        response = read_batch(*binding, requests=[req], max_chars=7200)
        first = response["items"][0]["result"]
        token = first["next_page_token"]
        self.assertTrue(token)
        opts = dict(query="CARD_OFF", view="compact", page_token=token, max_chars=11000)
        for change in ({"query": "CARD_ON"}, {"repo_id": "B"}, {"page_size": 1}, {"path": "src"}):
            with self.assertRaises(SourceAccessError):
                source_search(*binding, **{**opts, **change})
        hits = list(first["items"])
        self.assertIsNone(first["item_fragment"])
        page = source_search(*binding, **opts)
        self.assertEqual(page["items"], source_search(*binding, **opts)["items"])
        hits.extend(page["items"])
        while page["next_page_token"]:
            self.assertLessEqual(len(hits), len(expected))
            page = source_search(*binding, query="CARD_OFF", view="compact",
                                 page_token=page["next_page_token"], max_chars=3200)
            hits.extend(page["items"])
            self.assertIsNone(page["item_fragment"])
        self.assertTrue(page["scan_complete"])
        # A smaller scan slice rotates repositories sooner. Every hit must survive once.
        self.assertCountEqual([item["value"] for item in hits], expected)

    def test_related_hit_precedes_exhaustion_of_large_primary(self):
        for i in range(SCAN_FILES + 1):
            self.put(f"A/bulk/{i}.c", b"int unrelated;")
        binding = self.create(related_repositories=["B"])
        for view in ("legacy", "compact"):
            with self.subTest(view=view):
                pages = self.pages(binding, view)
                self.assertFalse(pages[0]["scan_complete"])
                self.assertEqual(pages[0]["scanned_files"], SCAN_FILES)
                self.assertEqual([h["repo_id"] for h in pages[0]["hits"]], ["B"] * 5)
                self.assertEqual(pages[-1]["scanned_files"], SCAN_FILES + 3)
                self.assertEqual(pages[-1]["total_hits"], 12)

    def test_multiline_file_offsets_resume_in_both_views(self):
        binding = self.create(related_repositories=["B"])
        expected = [(repo, line) for repo, count in (("A", 7), ("B", 5)) for line in range(1, count + 1)]
        for view in ("legacy", "compact"):
            for size in (1, 4):
                with self.subTest(view=view, size=size):
                    pages = self.pages(binding, view, page_size=size)
                    hits = [(h["repo_id"], h["line"]) for page in pages for h in page["hits"]]
                    self.assertCountEqual(hits, expected)
                    self.assertEqual({repo for repo, _ in hits[:max(2, size)]}, {"A", "B"})
                    self.assertEqual(pages[-1]["scanned_files"], 2)
                    self.assertEqual(pages[-1]["total_hits"], len(expected))

    def test_three_repositories_rotate_across_replayable_query_bound_pages(self):
        self.put("C/src/worker.c", b"void detach(void) { unbind(CARD_OFF); }")
        binding = self.create(related_repositories=["B", "C"])
        for view, key in (("legacy", "cursor"), ("compact", "page_token")):
            with self.subTest(view=view):
                pages = self.pages(binding, view, page_size=1)
                self.assertEqual([p["hits"][0]["repo_id"] for p in pages[:3]], ["A", "B", "C"])
                options = {key: pages[0]["next_" + key], "view": view, "page_size": 1}
                replay = source_search(*binding, query="CARD_OFF", **options)
                field = "hits" if view == "legacy" else "items"
                self.assertEqual(replay[field], pages[1][field])
                with self.assertRaises(SourceAccessError):
                    source_search(*binding, query="CARD_ON", **options)

    def test_compact_diagnostics_paginate_before_resuming_search(self):
        for i in range(24):
            self.put(f"A/bulk/{i}.bin", b"\x00")
            self.put(f"B/bulk/{i}.c", b"int unrelated;")
        binding = self.create(related_repositories=["B"])
        pages = self.pages(binding, "compact", max_chars=2500)
        self.assertGreater(len(pages), 12)  # Diagnostics spill onto their own page.
        items = [i for page in pages for i in page["items"]]
        skipped = [i["value"]["path"] for i in items if i["item_type"] == "skipped"]
        self.assertCountEqual(skipped, [f"bulk/{i}.bin" for i in range(24)])
        self.assertEqual(len({h["evidence_handle"] for page in pages for h in page["hits"]}), 12)
        self.assertEqual(sum(len(p["hits"]) for p in pages), 12)

    def test_fixed_repository_and_legacy_task_keep_single_repository_order(self):
        for repo, binding, options in (("B", self.create(related_repositories=["B"]), {"repo_id": "B"}),
                                       ("A", self.create(), {})):
            with self.subTest(repo=repo):
                pages = self.pages(binding, "legacy", page_size=2, **options)
                hits = [(h["repo_id"], h["line"]) for page in pages for h in page["hits"]]
                self.assertEqual(hits, [(repo, i) for i in range(1, 6 if repo == "B" else 8)])

    def test_moved_related_directories_remain_searchable_from_saved_evidence(self):
        self.put("B/src/unread.c", b"int CARD_OFF;")
        binding = self.create(related_repositories=["B"])
        direct = source_search(*binding, query="CARD_OFF", repo_id="B", path="src/worker.c")
        self.assertEqual(len(direct["hits"]), 5)
        repo = self.root / "repositories/B"
        for directory, relative in ((repo / "src", "src"), (repo, ".")):
            directory.rename(self.root / ("removed-" + directory.name))
            with self.subTest(missing=relative):
                found = source_search(*binding, query="CARD_OFF", repo_id="B")
                self.assertEqual(found["hits"], direct["hits"])
                self.assertIn(relative, [item["path"] for item in found["failures"]])
                cross = source_search(*binding, query="CARD_OFF", view="compact")
                hits = [i["value"] for i in cross["items"] if i["item_type"] == "hit"]
                self.assertEqual([h for h in hits if h["repo_id"] == "B"], direct["hits"])
                self.assertTrue(any(i["item_type"] == "failure" for i in cross["items"]))
                root = source_index(*binding, repo_id="B")
                self.assertEqual([(f["path"], f["entry_type"]) for f in root["files"]], [("src", "directory")])
                folder = source_index(*binding, repo_id="B", path="src")
                self.assertEqual([f["path"] for f in folder["files"]], ["src/worker.c"])
                self.assertTrue(folder["failures"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
