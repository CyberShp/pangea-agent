from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class IncrementalRecordRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_id: str = Field(min_length=1)
    record_id: str = Field(min_length=1)


class IncrementalRequest(BaseModel):
    """Explicit user input; never an inferred semantic impact assessment."""
    model_config = ConfigDict(extra="forbid")
    parent_run_id: str = Field(min_length=1)
    mode: Literal["supplement", "changed-files"]
    instruction: str = ""
    selected_unit_ids: list[str] = Field(default_factory=list)
    selected_records: list[IncrementalRecordRef] = Field(default_factory=list)
    changed_paths: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_request(self) -> "IncrementalRequest":
        if self.mode == "changed-files" and not self.changed_paths:
            raise ValueError("文件变更分析需要明确 changed_paths")
        if self.mode == "supplement" and not self.instruction.strip():
            raise ValueError("定向补充需要 instruction 说明补充目标")
        if self.mode == "supplement" and self.changed_paths:
            raise ValueError("定向补充使用父 Run 冻结源码；文件变更请选 changed-files")
        return self


class FlowBaselineRef(BaseModel):
    """An explicitly selected, immutable, previously reviewed flow version."""
    model_config = ConfigDict(extra="forbid")
    run_id: str = Field(min_length=1)
    version_id: str = Field(min_length=1)


class ModelSettings(BaseModel):
    """Only non-secret, declared generation metadata; never provider credentials."""
    model_config = ConfigDict(extra="ignore")
    provider: str | None = None
    model_revision: str | None = None
    system_fingerprint: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    seed: int | None = None
    reasoning_effort: str | None = None


class TestToolSource(BaseModel):
    """Explicit read-only reference selection, never source ownership."""
    model_config = ConfigDict(extra="forbid")
    repo_id: str = Field(min_length=1)
    paths: list[str] = Field(min_length=1)


class TaskContract(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str | None = None
    data_root: str = "pangea-data"
    # New runs are explicitly versioned by the caller.  ``None`` is retained
    # for old frozen contracts, which remain read-only compatible.
    workflow_version: Literal["legacy-v1", "source-first-v1"] | None = None
    analysis_profile: Literal["behavior-test-v1", "behavior-test-v2"] | None = None
    source_investigation_policy: Literal["repository-local-v1"] | None = None
    runtime_commit: str | None = None
    runtime_provenance: dict | None = None
    incremental_request: IncrementalRequest | None = None
    flow_baseline: FlowBaselineRef | None = None
    model_settings: ModelSettings | None = None
    analysis_settings: dict[str, Any] | None = None
    model_id: str | None = None
    effective_context_budget: int | None = Field(default=None, gt=0)
    mode: Literal["module_analysis", "mr_analysis"] = "module_analysis"
    repository: str | None = None
    repositories: list[str] = Field(default_factory=list)
    # Omit this key on existing single-repository Runs, including after resume.
    related_repositories: list[str] | None = None
    target: str
    source_scope: list[str] = Field(default_factory=list)
    expected_scope_revision: str | None = None
    test_tool_sources: list[TestToolSource] = Field(default_factory=list)
    expected_test_tool_revision: str | None = None
    context_scope: list[str] | None = Field(
        default=None,
        description=(
            "仅用于理解和证据定位的冻结上下文路径；不产生源码覆盖义务，"
            "且不会触发展开声明实现。"
        ),
    )
    focus: list[str] = Field(default_factory=list)
    asset_ids: list[str] = Field(default_factory=list)
    asset_revisions: dict[str, str] | None = None
    test_case_examples: list[str] = Field(default_factory=list)
    mr_url: str | None = None

    @field_validator("focus", "asset_ids", "test_case_examples", mode="before")
    @classmethod
    def discard_blank_optional_items(cls, value):
        """Treat blank optional list entries as an omitted selection."""

        if not isinstance(value, list):
            return value
        return [item.strip() if isinstance(item, str) else item for item in value
                if not isinstance(item, str) or item.strip()]

    @field_validator("related_repositories")
    @classmethod
    def validate_related_repositories(cls, value: list[str] | None) -> list[str] | None:
        if not value:
            return None
        if any(not repo or repo.strip() != repo or repo in {".", ".."}
               or any(c in repo for c in "/\\:\0") for repo in value):
            raise ValueError("关联源码仓必须使用已登记的仓库名")
        if len(value) != len(set(value)):
            raise ValueError("关联源码仓不能重复")
        return value

    @model_validator(mode="after")
    def validate_mode(self) -> "TaskContract":
        if self.related_repositories:
            if not self.repository or self.repositories or self.repository in self.related_repositories:
                raise ValueError("关联源码仓需要单个主仓，且不能包含主仓")
            if self.analysis_profile != "behavior-test-v2" or self.source_investigation_policy != "repository-local-v1":
                raise ValueError("关联源码仓仅支持 behavior-test-v2 和 repository-local-v1")
        if self.source_investigation_policy and self.workflow_version != "source-first-v1":
            raise ValueError("仓内调查仅支持 source-first-v1")
        if self.test_tool_sources and self.workflow_version != "source-first-v1":
            raise ValueError("测试工具参考仅支持 source-first-v1 新 Run")
        if self.flow_baseline and (self.workflow_version != "source-first-v1" or self.analysis_profile != "behavior-test-v2"):
            raise ValueError("流程基线仅支持 source-first-v1 / behavior-test-v2 新场景 Run")
        if self.incremental_request and self.workflow_version != "source-first-v1":
            raise ValueError("增量分析仅支持 source-first-v1 独立新 Run")
        if self.analysis_profile == "behavior-test-v2":
            from pangea_agent.analysis_scenarios import SCENES
            settings = self.analysis_settings or {}
            policy = settings.get("review_policy", "disabled")
            if policy not in ("disabled", "enabled") or (policy == "enabled" and settings.get("mode") != "depth"):
                raise ValueError("仅深度模式支持显式启用独立盲审和对照复审")
            dts_ctx = settings.get("dts_context")
            if (self.workflow_version != "source-first-v1" or not {"scenario", "mode"}.issubset(settings)
                    or set(settings) - {"scenario", "mode", "objective", "dts_context", "review_policy"}
                    or not isinstance(settings.get("scenario"), str) or not isinstance(settings.get("mode"), str)
                    or ("objective" in settings and settings["objective"] not in {"product-behavior", "interface-contract"})
                    or ("dts_context" in settings and dts_ctx is not None and not isinstance(dts_ctx, dict))
                    or settings.get("scenario") not in SCENES or settings.get("mode") not in {"depth", "speed"}):
                raise ValueError("behavior-test-v2 requires a supported scenario and depth/speed mode")
            if self.asset_revisions and not set(self.asset_revisions).issubset(self.asset_ids):
                raise ValueError("资产修订必须属于本次选择的 asset_ids")
            return self._validate_repository()
        if self.workflow_version == "source-first-v1" and self.analysis_settings is not None:
            if self.analysis_settings not in ({"scenario": "module-analysis", "mode": "depth"}, {"scenario": "module-analysis", "mode": "speed"}):
                raise ValueError("source-first-v1 supports module-analysis with depth or speed mode")
        return self._validate_repository()

    def _validate_repository(self) -> "TaskContract":
        if bool(self.repository) == bool(self.repositories):
            raise ValueError("任务契约必须且只能指定 repository 或 repositories")
        if self.mode == "mr_analysis" and not self.mr_url:
            raise ValueError("MR 分析必须提供 mr_url；内部 Agent MCP 不可用时应终止任务")
        return self
