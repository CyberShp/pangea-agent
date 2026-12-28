"""Private coverage package availability and fresh scans of the actual installation."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pangea_agent.assets import asset_detail
from pangea_agent.documents.coverage_query import local_query_skill, query_coverage


class LocalCoveragePackage(unittest.TestCase):
    def test_missing_script_and_rescan(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"PANGEA_LOCAL_SKILLS_ROOT": root}):
            package = Path(root) / "coverage-query"
            self.assertEqual(local_query_skill()["missing_files"], ["SKILL.md", "scripts/coverage_query.py"])
            (package / "scripts").mkdir(parents=True)
            (package / "SKILL.md").write_text("fixture", encoding="utf-8")
            self.assertFalse(local_query_skill()["available"])
            self.assertEqual(local_query_skill()["missing_files"], ["scripts/coverage_query.py"])
            script = package / "scripts" / "coverage_query.py"
            script.write_text("# fixture", encoding="utf-8")
            self.assertEqual(local_query_skill()["placement"], str(package))
            self.assertTrue(local_query_skill()["available"])
            script.unlink()
            self.assertFalse(local_query_skill()["available"])

    def test_paginated_skill_asset_and_platform_error(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"PANGEA_LOCAL_SKILLS_ROOT": root}):
            package = Path(root) / "coverage-query"
            (package / "scripts").mkdir(parents=True)
            (package / "SKILL.md").write_text("fixture", encoding="utf-8")
            script = package / "scripts/coverage_query.py"
            script.write_text("""import json, sys
offset = int(sys.argv[sys.argv.index("--offset") + 1])
mode = sys.argv[sys.argv.index("--product") + 1]
group = {"source": "summary", "uncovered_functions": ["core"]}
page = {"status": "success", "scope": {"requested": "module/x", "recursive": True},
        "snapshot": {"sources": [{"source": "summary", "coverage_timestamp": "stable"}]},
        "pagination": {"has_more": offset == 0, "continue_with": {"offset": 1, "limit": 1}, "total_files": 2}}
if mode == "failure":
    page = {"status": "error", "message": "platform unavailable"}
elif mode == "legacy" or (mode == "mixed" and offset == 0):
    page["uncovered_functions"] = [{**group, "file_path": f"module/x/core{offset}.c"}]
else:
    page["uncovered"] = {"functions": [{**group, "relative_path": f"module/x/core{offset}.c"}]}
print(json.dumps(page))
""", encoding="utf-8")

            def query(mode):
                return query_coverage(root, {"product": mode, "c_version": "C 1", "scope": "module/x"})

            for mode in ("legacy", "modern"):
                result = query(mode)
                self.assertEqual(result["status"], "success", result)
                self.assertTrue(result["pagination"]["complete"])
                self.assertEqual(result["record_count"], 2)
                asset = asset_detail(root, result["asset"]["asset_id"])["asset"]
                self.assertEqual(asset["status"], "available")
            for mode in ("mixed", "failure"):
                result = query(mode)
                self.assertEqual(result["status"], "error")
                self.assertIsNone(result["asset"])

    def test_missing_mount_never_executes_from_cwd(self):
        with patch.dict(os.environ, {"PANGEA_LOCAL_SKILLS_ROOT": "."}):
            self.assertFalse(local_query_skill()["available"])
            self.assertIsNone(local_query_skill()["root_path"])


if __name__ == "__main__":
    unittest.main()
