"""End-to-end verification of externalized test_capabilities freezing, Gate-4 filtering, and input-read."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_tool_sources as fixtures
from pangea_agent.agent_io import read_json
from pangea_agent.cli.adapter_api import bind_action, settle_action
from pangea_agent.cli.source_first_api import input_read, plan_write, work_finish
from pangea_agent.test_capabilities import (
    _card_fingerprint,
    resolve_knowledge_pack_dir,
    resolve_knowledge_pack_layers,
)


class TestCapabilitiesFreezeVerification(unittest.TestCase):
    setUp = fixtures.TestToolSources.setUp
    put = fixtures.TestToolSources.put
    create = fixtures.TestToolSources.create

    def _write_pack_card(self, tier: str, card_id: str, payload: dict, *, pack_name: str = "knowledge-pack") -> None:
        card_dir = self.root / pack_name / "cards" / tier
        card_dir.mkdir(parents=True, exist_ok=True)
        (card_dir / f"{card_id}.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    def _make_formal_card(
        self,
        card_id: str,
        *,
        title: str,
        status: str = "human_attested",
        execute: list | None = None,
        extra: dict | None = None,
    ) -> dict:
        card = {
            "id": card_id,
            "title": title,
            "domain": "network",
            "intent": f"验证 {title}",
            "source_modules": ["conn_mgr"],
            "required_roles": ["host"],
            "side_effect": "mutating",
            "status": status,
            "parameters": ["${resource.data_nic}"],
            "precheck": ["ip link show ${resource.data_nic}"],
            "execute": execute or ["ip link set ${resource.data_nic} down"],
            "verify_effect": ["ip -br link show ${resource.data_nic}"],
            "cleanup": ["ip link set ${resource.data_nic} up"],
        }
        if status == "verified":
            card["proof"] = {
                "transcript_sha256": "b" * 64,
                "command_ids": ["cmd-1001"],
            }
        else:
            card["attestation"] = {"attested_by": "qa-lead", "reason": "标准测试动作"}
        if extra:
            card.update(extra)
        return card

    def test_empty_knowledge_pack_adds_zero_task_inputs_overhead(self):
        _, run, planning = self.create([])
        frozen = read_json(run / "inputs" / "test-capabilities.json")
        self.assertEqual(frozen["format_version"], "test-capabilities-v1")
        self.assertEqual(frozen["count"], 0)
        self.assertEqual(frozen["items"], [])
        input_ids = [item["input_id"] for item in planning["inputs"]]
        self.assertNotIn("test_capabilities", input_ids)

    def test_formal_cards_freeze_once_exclude_drafts_scrub_ips_and_work_with_input_read(self):
        # 1. Draft card -> must NEVER be frozen into analysis Run
        self._write_pack_card("drafts", "net.draft_only", {
            "id": "net.draft_only",
            "title": "草稿未背书手段",
            "domain": "network",
            "intent": "草稿不应进入冻结目录",
            "side_effect": "mutating",
            "status": "draft",
            "execute": ["ip link set ${resource.data_nic} down"],
            "verify_effect": ["ip link show ${resource.data_nic}"],
            "cleanup": ["ip link set ${resource.data_nic} up"],
        })
        # 2. Unstamped fake attested card -> rejected by Gate-4 stamp check
        self._write_pack_card("attested", "net.fake_attested", {
            "id": "net.fake_attested",
            "title": "伪造背书手段",
            "domain": "network",
            "intent": "缺少背书人应被过滤",
            "side_effect": "readonly",
            "status": "human_attested",
            "attestation": {"attested_by": "", "reason": ""},
            "execute": ["ethtool -S ${resource.data_nic}"],
            "verify_effect": ["echo ok"],
        })
        # 3. Valid human_attested card (with accidental IP literal that must be scrubbed)
        self._write_pack_card("attested", "net.port.link_flap", {
            "id": "net.port.link_flap",
            "title": "业务网口链路闪断与恢复",
            "domain": "network",
            "intent": "验证业务承载口瞬断后的连接保持或自动重连",
            "source_modules": ["conn_mgr"],
            "required_roles": ["host"],
            "side_effect": "mutating",
            "status": "human_attested",
            "parameters": ["${resource.data_nic}"],
            "precheck": ["ip link show ${resource.data_nic}"],
            "execute": ["ip link set ${resource.data_nic} down && ping -c 1 192.168.88.10 || true"],
            "verify_effect": ["ip -br link show ${resource.data_nic}"],
            "cleanup": ["ip link set ${resource.data_nic} up"],
            "attestation": {"attested_by": "qa-lead", "reason": "实验室通用业务网口闪断标准手段"},
        })
        # 4. Valid verified card (takes precedence over attested if same ID)
        self._write_pack_card("verified", "hw.pcie.flr_reset", {
            "id": "hw.pcie.flr_reset",
            "title": "接口卡功能级复位（FLR）与队列巡检",
            "domain": "hardware",
            "intent": "验证接口卡触发功能级复位后业务队列重建且无队列空洞",
            "source_modules": ["queue_drv"],
            "required_roles": ["host"],
            "side_effect": "mutating",
            "status": "verified",
            "parameters": ["${resource.bdf}"],
            "precheck": ["lspci -s ${resource.bdf}"],
            "execute": ["echo 1 > /sys/bus/pci/devices/${resource.bdf}/reset"],
            "verify_effect": ["cat /sys/kernel/debug/queue_state"],
            "cleanup": ["test -e /sys/bus/pci/devices/${resource.bdf}/reset"],
            "proof": {
                "transcript_sha256": "a" * 64,
                "command_ids": ["cmd-0001", "cmd-0002"],
            },
        })

        created, run, planning = self.create([])
        run_id = created["run_id"]
        frozen = read_json(run / "inputs" / "test-capabilities.json")
        self.assertEqual(frozen["count"], 2)
        ids = [item["id"] for item in frozen["items"]]
        self.assertEqual(ids, ["hw.pcie.flr_reset", "net.port.link_flap"])
        # Accidental environment IP must be scrubbed while preserving ${resource.*}
        flap = next(item for item in frozen["items"] if item["id"] == "net.port.link_flap")
        self.assertNotIn("192.168.88.10", json.dumps(flap, ensure_ascii=False))
        self.assertIn("${env.ip}", json.dumps(flap, ensure_ascii=False))
        self.assertIn("${resource.data_nic}", json.dumps(flap, ensure_ascii=False))

        # Planning task must expose test_capabilities via input-read
        self.assertIn("test_capabilities", [item["input_id"] for item in planning["inputs"]])
        plan_binding = (str(self.root), run_id, planning["action_id"], "planner")
        bind_action(*plan_binding)
        plan_read = input_read(*plan_binding, input_id="test_capabilities")
        self.assertIn("hw.pcie.flr_reset", plan_read["text"])

        # Mutate live knowledge-pack AFTER Run creation -> advancing to analysis MUST still see frozen snapshot!
        self._write_pack_card("attested", "late.added.card", {
            "id": "late.added.card",
            "title": "运行中途新增手段",
            "domain": "proc",
            "intent": "不应渗入已冻结 Run",
            "side_effect": "readonly",
            "status": "human_attested",
            "attestation": {"attested_by": "qa", "reason": "late"},
            "execute": ["ps aux"],
            "verify_effect": ["echo ok"],
        })
        saved = plan_write(*plan_binding, expected_revision=0, unit={
            "title": "连接管理",
            "purpose": "验证链路恢复",
            "owned_files": planning["owned_scope_paths"],
        })
        work_finish(*plan_binding, revision=saved["revision"])
        settle_action(*plan_binding[:3])

        action = next(a for a in read_json(run / "progress.json")["actions"].values() if a["role"] == "analysis")
        analysis_task = read_json(Path(action["task_path"]))
        self.assertIn("test_capabilities", [item["input_id"] for item in analysis_task["inputs"]])
        worker_binding = (str(self.root), run_id, action["action_id"], "worker")
        bind_action(*worker_binding)
        worker_read = input_read(*worker_binding, input_id="test_capabilities")
        self.assertIn("net.port.link_flap", worker_read["text"])
        self.assertNotIn("late.added.card", worker_read["text"])

    def test_dual_layer_resolution_union_and_conflict_precedence(self):
        # Official layer: official-only card + conflict card + prefer-local card
        off_only = self._make_formal_card("off.only.card", title="官方独有故障手段", status="verified")
        off_conflict = self._make_formal_card(
            "shared.unconfirmed.card",
            title="官方最新版（未确认冲突应胜出）",
            status="verified",
            execute=["ethtool -r ${resource.data_nic}"],
        )
        off_override_target = self._make_formal_card(
            "shared.prefer_local.card",
            title="官方基线手段（已确认本地覆盖）",
            status="human_attested",
        )
        off_override_fp = _card_fingerprint(off_override_target)

        self._write_pack_card("verified", "off.only.card", off_only, pack_name="official-knowledge-pack")
        self._write_pack_card("verified", "shared.unconfirmed.card", off_conflict, pack_name="official-knowledge-pack")
        self._write_pack_card("attested", "shared.prefer_local.card", off_override_target, pack_name="official-knowledge-pack")
        # Draft in official must still be excluded
        self._write_pack_card("drafts", "off.draft.card", {
            "id": "off.draft.card",
            "title": "官方草稿",
            "domain": "network",
            "intent": "草稿不冻结",
            "side_effect": "readonly",
            "status": "draft",
            "execute": ["echo draft"],
            "verify_effect": ["echo ok"],
        }, pack_name="official-knowledge-pack")

        # Local layer: local-only card + unconfirmed conflict + confirmed prefer_local override
        loc_only = self._make_formal_card("loc.only.card", title="本地新增手段", status="human_attested")
        loc_unconfirmed = self._make_formal_card(
            "shared.unconfirmed.card",
            title="本地旧副本（未确认不得覆盖官方新版）",
            status="human_attested",
            execute=["ip link set ${resource.data_nic} down"],
        )
        loc_prefer = self._make_formal_card(
            "shared.prefer_local.card",
            title="本地已确认覆盖手段",
            status="human_attested",
            execute=["ip link set ${resource.data_nic} mtu 9000"],
            extra={
                "prefer_local": True,
                "acknowledged_official_sha256": off_override_fp,
            },
        )
        self._write_pack_card("attested", "loc.only.card", loc_only, pack_name="knowledge-pack")
        self._write_pack_card("attested", "shared.unconfirmed.card", loc_unconfirmed, pack_name="knowledge-pack")
        self._write_pack_card("attested", "shared.prefer_local.card", loc_prefer, pack_name="knowledge-pack")

        # Layer path resolution checks
        layers = resolve_knowledge_pack_layers(self.root)
        self.assertEqual(layers["official_dir"], (self.root / "official-knowledge-pack").resolve())
        self.assertEqual(layers["local_dir"], (self.root / "knowledge-pack").resolve())
        self.assertEqual(resolve_knowledge_pack_dir(self.root), ((self.root / "knowledge-pack").resolve(), "default"))

        _, run, planning = self.create([])
        frozen = read_json(run / "inputs" / "test-capabilities.json")
        self.assertEqual(frozen["format_version"], "test-capabilities-v1")
        self.assertEqual(frozen["count"], 4)
        by_id = {item["id"]: item for item in frozen["items"]}
        self.assertEqual(
            sorted(by_id),
            ["loc.only.card", "off.only.card", "shared.prefer_local.card", "shared.unconfirmed.card"],
        )
        self.assertEqual(by_id["off.only.card"]["title"], "官方独有故障手段")
        self.assertEqual(by_id["loc.only.card"]["title"], "本地新增手段")
        self.assertEqual(by_id["shared.unconfirmed.card"]["title"], "官方最新版（未确认冲突应胜出）")
        self.assertEqual(by_id["shared.unconfirmed.card"]["status"], "verified")
        self.assertEqual(by_id["shared.prefer_local.card"]["title"], "本地已确认覆盖手段")
        self.assertIn("ip link set ${resource.data_nic} mtu 9000", by_id["shared.prefer_local.card"]["action_summary"][0])
        self.assertIn("test_capabilities", [item["input_id"] for item in planning["inputs"]])

    def test_resolve_layers_priority_and_same_physical_path(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PANGEA_VERIFY_KNOWLEDGE_PACK", None)
            os.environ.pop("PANGEA_VERIFY_OFFICIAL_KNOWLEDGE_PACK", None)
            # Without official dir or settings, official_dir is None
            layers = resolve_knowledge_pack_layers(self.root)
            self.assertIsNone(layers["official_dir"])
            self.assertEqual(layers["local_dir"], (self.root / "knowledge-pack").resolve())

            # Env override priority when verify-settings.json absent
            custom_loc = self.root / "env-local"
            custom_off = self.root / "env-official"
            with patch.dict(os.environ, {
                "PANGEA_VERIFY_KNOWLEDGE_PACK": str(custom_loc),
                "PANGEA_VERIFY_OFFICIAL_KNOWLEDGE_PACK": str(custom_off),
            }):
                env_layers = resolve_knowledge_pack_layers(self.root)
                self.assertEqual(env_layers["local_dir"], custom_loc.resolve())
                self.assertEqual(env_layers["local_source_kind"], "env")
                self.assertEqual(env_layers["official_dir"], custom_off.resolve())
                self.assertEqual(env_layers["official_source_kind"], "env")

                # verify-settings.json overrides env vars, and pointing both to same physical path reads once
                same_pack = self.root / "shared-pack"
                self._write_pack_card(
                    "attested",
                    "same.path.card",
                    self._make_formal_card("same.path.card", title="同路径去重卡片"),
                    pack_name="shared-pack",
                )
                settings_dir = self.root / ".pangea"
                settings_dir.mkdir(parents=True, exist_ok=True)
                (settings_dir / "verify-settings.json").write_text(json.dumps({
                    "knowledge_pack_dir": str(same_pack),
                    "official_knowledge_pack_dir": str(same_pack),
                }), encoding="utf-8")

                cfg_layers = resolve_knowledge_pack_layers(self.root)
                self.assertEqual(cfg_layers["local_dir"], same_pack.resolve())
                self.assertEqual(cfg_layers["official_dir"], same_pack.resolve())
                self.assertEqual(cfg_layers["local_source_kind"], "verify_settings")

                _, run, _ = self.create([])
                frozen = read_json(run / "inputs" / "test-capabilities.json")
                self.assertEqual(frozen["count"], 1)
                self.assertEqual(frozen["items"][0]["id"], "same.path.card")


if __name__ == "__main__":
    unittest.main()
