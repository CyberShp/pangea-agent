"""Coverage skill selection, package availability and isolated execution."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from pangea_agent.assets import asset_detail
from pangea_agent.documents.coverage_query import collect_pages, local_query_skill, query_coverage


class LocalCoveragePackage(unittest.TestCase):
    def test_request_identity_conflicts_alias_and_legacy(self):
        with TemporaryDirectory() as root:
            package = Path(root) / "skill"
            (package / "scripts").mkdir(parents=True)
            (package / "SKILL.md").write_text("fixture")
            request = {"product": "A", "c_version": "new", "b_version": "B1", "scope": "M"}
            identity = {key: request[key] for key in ("product", "c_version", "b_version")}

            def run(fields):
                page = {"status": "success", "scope": {"requested": "M", "recursive": True},
                        "pagination": {"has_more": False, "returned_files": 1, "total_files": 1},
                        "uncovered_functions": [{"source": "summary", "file_path": "M/a.c",
                                                 "uncovered_functions": ["foo"]}], **fields}
                (package / "scripts/coverage_query.py").write_text(f"print({json.dumps(page)!r})")
                result = query_coverage(root, request, skill_root=str(package))
                self.assertEqual(json.loads(Path(result["raw_path"]).read_text())["status"], "success")
                return result

            for key in identity:
                result = run({**identity, key: "other", "query_resolution": {"status": "matched"}})
                self.assertIsNone(result["asset"])
                self.assertEqual(result["status"], "error")
                self.assertEqual(result["query_identity"]["conflicts"], [key])
            self.assertEqual(run(identity)["query_identity"]["status"], "matched")
            resolved = {**identity, "product": "Product A"}
            mapping = {"status": "matched", "requested": identity, "resolved": resolved}
            canonical = {"status": "matched", "product": "A", "version": "A new", "version_id": "canonical"}
            for fields in ({}, {**resolved, "query_resolution": mapping},
                           {**identity, "c_version": "A new", "query_resolution": canonical}):
                result = run(fields)
                self.assertEqual(result["status"], "success", result)
                self.assertEqual(result["query_identity"]["status"], "unverified")
                self.assertTrue(result["warnings"])
                self.assertEqual(result["asset"]["status"], "available")
                self.assertEqual(result["query_resolution"], fields.get("query_resolution"))

    def test_pagination_counts_and_ranges_preserve_partial_data(self):
        with TemporaryDirectory() as root:
            def collect(*parts):
                pages = iter(parts)

                def respond(argv, *, stdout, **kwargs):
                    page = {"status": "success", "scope": {"requested": "M", "recursive": True},
                            "snapshot": {"sources": [{"source": "summary", "coverage_timestamp": "t"}]},
                            "pagination": next(pages)}
                    stdout.write(json.dumps(page).encode())
                    return type("Result", (), {"returncode": 0})

                with patch("pangea_agent.documents.coverage_query.subprocess.run", side_effect=respond):
                    return collect_pages(["query", "--scope", "M"], Path(root), 10)[0]

            tail = {"returned_files": 1, "has_more": False, "total_files": 50}
            first = {**tail, "has_more": True, "returned_files": 49, "continue_with": {"offset": 49}}
            for parts, expected, count in [
                ([tail], False, 1), ([first, tail], True, 50),
                ([{**tail, "total_files": 0, "returned_files": 0}], True, 0),
                ([{**tail, "total_files": None}], False, 1),
                ([{**first, "continue_with": {"offset": 50}}, tail], False, 50),
                ([{**first, "continue_with": {"offset": 0}}], False, 49),
                ([first, {**tail, "offset": 0}], False, 50),
                ([first, {**tail, "total_files": 49}], False, 50),
            ]:
                data = collect(*parts)
                self.assertEqual(data["pagination"]["complete"], expected, parts)
                self.assertEqual(data["pagination"]["returned_files"], count)
                self.assertEqual(len(data["pagination"]["pages"]), len(parts))
                self.assertEqual(data["status"], "success" if expected else "partial")
                if not expected:
                    self.assertTrue(data["warnings"])

    def test_bound_package_is_independent_of_legacy_mount_and_query_fields(self):
        with TemporaryDirectory() as root, patch.dict(os.environ, {"PANGEA_LOCAL_SKILLS_ROOT": root}):
            legacy = Path(root) / "coverage-query"
            selected = Path(root) / "团队查询 (新版)"
            for package in (legacy, selected):
                (package / "scripts").mkdir(parents=True)
                (package / "SKILL.md").write_text("fixture", encoding="utf-8")
                (package / "scripts/coverage_query.py").write_text(
                    "import json, sys\nfrom pathlib import Path\n"
                    "print(json.dumps({'status':'no_data', 'message':Path(__file__).parents[1].name,"
                    " 'warnings':sys.argv[1:]}))", encoding="utf-8")
            query = {"product": "--coverage-skill-root=spoof", "c_version": "-3", "scope": "--scope",
                     "b_version": "--no-recursive", "skill_root": str(legacy)}
            self.assertEqual(local_query_skill(str(selected))["root_path"], str(selected))
            result = query_coverage(root, query, skill_root=str(selected))
            self.assertEqual(result["message"], selected.name)
            self.assertEqual(result["warnings"][:6], ["combined", "--product=--coverage-skill-root=spoof",
                             "--version=-3", "--scope=--scope", "--recursive", "--b-version=--no-recursive"])
            self.assertEqual(query_coverage(root, query)["message"], legacy.name)
            (selected / "scripts/coverage_query.py").unlink()
            for invalid in (str(selected), "relative", ""):
                self.assertFalse(local_query_skill(invalid)["available"])
                with self.assertRaises(ValueError):
                    query_coverage(root, query, skill_root=invalid)

    def test_binding_rejects_redirected_package_script_directory_and_entry_point(self):
        with TemporaryDirectory() as root:
            target = Path(root) / "external"
            package = Path(root) / "chosen"
            (target / "scripts").mkdir(parents=True)
            (target / "SKILL.md").write_text("fixture", encoding="utf-8")
            (target / "scripts/coverage_query.py").write_text("raise Exception('external')", encoding="utf-8")
            try:
                package.symlink_to(target, target_is_directory=True)
            except OSError as error:
                self.skipTest(str(error))
            self.assertFalse(local_query_skill(str(package))["available"])
            package.unlink()
            package.mkdir()
            (package / "SKILL.md").write_text("fixture", encoding="utf-8")
            scripts = package / "scripts"
            scripts.symlink_to(target / "scripts", target_is_directory=True)
            self.assertFalse(local_query_skill(str(package))["available"])
            scripts.unlink()
            scripts.mkdir()
            (scripts / "coverage_query.py").symlink_to(target / "scripts/coverage_query.py")
            self.assertFalse(local_query_skill(str(package))["available"])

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
