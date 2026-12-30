import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skill/tiangong-lca-audit"
DOCUMENT_DECOMPOSE_SKILL = ROOT / "skill/document-granular-decompose"


def load_document_decompose_script():
    script = DOCUMENT_DECOMPOSE_SKILL / "scripts/mineru_fulltext_extract.py"
    spec = importlib.util.spec_from_file_location("mineru_fulltext_extract", script)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_skill_has_one_execution_guide():
    assert (SKILL / "SKILL.md").exists()
    assert not (SKILL / "prompts").exists()


def test_document_granular_decompose_skill_is_installed():
    assert (DOCUMENT_DECOMPOSE_SKILL / "SKILL.md").exists()
    assert (DOCUMENT_DECOMPOSE_SKILL / "agents/openai.yaml").exists()
    assert (DOCUMENT_DECOMPOSE_SKILL / "references/env.md").exists()
    assert (DOCUMENT_DECOMPOSE_SKILL / "references/request-response.md").exists()
    assert (DOCUMENT_DECOMPOSE_SKILL / "assets/config.example.env").exists()
    script = DOCUMENT_DECOMPOSE_SKILL / "scripts/mineru_fulltext_extract.py"
    assert script.exists()
    text = script.read_text(encoding="utf-8")
    assert "/mineru_with_images" in text
    assert "return_txt" in text


def test_env_example_contains_document_decompose_keys():
    env_example = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "UNSTRUCTURED_API_BASE_URL" in env_example
    assert "UNSTRUCTURED_AUTH_TOKEN" in env_example
    assert "UNSTRUCTURED_PROVIDER" in env_example
    assert "UNSTRUCTURED_MODEL" in env_example


def test_document_decompose_accepts_base_url_or_full_endpoint(monkeypatch):
    module = load_document_decompose_script()

    monkeypatch.setenv("UNSTRUCTURED_API_BASE_URL", "https://example.test")
    assert module.resolve_api_url("") == "https://example.test/mineru"

    monkeypatch.setenv(
        "UNSTRUCTURED_API_BASE_URL", "https://example.test/api/v1/mineru_with_images"
    )
    assert module.resolve_api_url("") == "https://example.test/api/v1/mineru_with_images"

    monkeypatch.setenv("UNSTRUCTURED_API_BASE_URL", "https://example.test/api/v1")
    assert module.resolve_api_url("") == "https://example.test/api/v1/mineru"


def test_skill_references_are_focused():
    expected = {
        "audit-policy.md",
        "input-contract.md",
        "process-audit.md",
        "model-audit.md",
        "output-contract.md",
        "correction-policy.md",
        "platform-operations.md",
        "taxonomy-guide.md",
        "expert-selection.md",
    }
    assert expected == {path.name for path in (SKILL / "references").glob("*.md")}


def test_expert_selection_is_private_and_requires_specific_confirmation():
    skill = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
    selection = (SKILL / 'references/expert-selection.md').read_text(encoding='utf-8')
    operations = (SKILL / 'references/platform-operations.md').read_text(encoding='utf-8')
    assert 'references/expert-selection.md' in skill
    assert 'cases/expert-directory/' in selection
    assert '不能凑足三人' in selection
    assert '用户确认具体任务及专家名单' in operations
    assert '推荐不等于分配授权' in operations
    assert '人工金标准' in selection


def test_platform_expert_proposal_requires_live_workload_and_deduplicated_increment():
    skill = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
    operations = (SKILL / 'references/platform-operations.md').read_text(encoding='utf-8')
    assert '工作量核对与披露（每次推荐必做）' in operations
    assert 'qry_review_get_member_workload' in operations
    assert 'qry_review_get_member_workload_items_v1' in operations
    for field in ('当前待审', '本批去重新增', '预计合计', '统计时间'):
        assert field in operations
    assert '每位专家按 review ID 去重' in operations
    assert '未知不能记为 0' in operations
    assert '已分配给该专家或已完成' in operations
    assert '专业准入' in operations
    assert '连续重复推荐' in operations
    assert '每次推荐必做的工作量核对与披露' in skill


def test_skill_navigation_mentions_every_reference():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    for reference in (SKILL / "references").glob("*.md"):
        assert f"references/{reference.name}" in skill_text


def test_skill_routes_batch_output_to_output_contract():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "批量审核时逐条生成独立报告" in skill_text
    assert "references/output-contract.md" in skill_text


def test_skill_requires_strict_dataset_type_and_linked_evidence():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    audit_policy = (SKILL / "references/audit-policy.md").read_text(encoding="utf-8")
    input_contract = (SKILL / "references/input-contract.md").read_text(encoding="utf-8")
    process_audit = (SKILL / "references/process-audit.md").read_text(encoding="utf-8")
    assert "数据集类型是否有边界和聚合层级证据支撑" in skill_text
    assert "不能把字段值当作默认可信结论" in process_audit
    assert "Partly terminated system" in process_audit
    assert "关联证据" in input_contract
    assert "不得因为页面主表未显示底层流属性而默认流、单位或类型正确" in input_contract
    assert "平台状态为“已通过”或存在历史通过记录" in audit_policy


def test_skill_requires_title_search_and_human_clearance_before_audit():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    audit_policy = (SKILL / "references/audit-policy.md").read_text(encoding="utf-8")
    input_contract = (SKILL / "references/input-contract.md").read_text(encoding="utf-8")
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")

    assert "审核前题目查重" in skill_text
    assert "UUID 不同" in audit_policy
    assert "完整原始 JSON 和版本" in audit_policy
    assert "暂停审核" in audit_policy
    assert "人工确认" in audit_policy
    assert "题目查重" in input_contract
    assert "题目查重" in platform_ops


def test_process_audit_covers_cfia_recycling_allocation_water_and_dqr():
    process_audit = (SKILL / "references/process-audit.md").read_text(encoding="utf-8")
    assert "cut-off" in process_audit
    assert "recycled-content" in process_audit
    assert "avoided burden" in process_audit
    assert "共用流" in process_audit
    assert "废水处理边界" in process_audit
    assert "DQR" in process_audit


def test_source_review_requires_supplementary_material_followup():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    process_audit = (SKILL / "references/process-audit.md").read_text(encoding="utf-8")
    input_contract = (SKILL / "references/input-contract.md").read_text(encoding="utf-8")
    assert "document-granular-decompose" in skill_text
    assert "document-granular-decompose" in process_audit
    assert "related_artifact_requirements" in skill_text
    assert "Supplementary Table S8" in process_audit
    assert "出版商/DOI 页面" in process_audit
    assert "related_artifact_requirements" in input_contract


def test_skill_documents_dynamic_results_and_precise_wording_boundaries():
    audit_policy = (SKILL / "references/audit-policy.md").read_text(encoding="utf-8")
    output_contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    assert "平台动态生成的 LCIA 结果" in audit_policy
    assert "无判定标准的程度词" in output_contract


def test_model_opinions_distinguish_edit_locations_from_generated_results():
    contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    guidance = contract.split("### 模型意见的定位", 1)[1].split("\n### ", 1)[0]
    for label in ("模型本身", "图中参考过程", "生成的结果过程", "原过程名",
                  "输入或输出", "流名称", "重新选流", "流属性", "单件量", "调用次数"):
        assert label in guidance
    assert "修改位置和复核位置" in guidance
    assert "不同对象需要分别修改时分条写" in guidance


def test_model_audit_traces_original_and_generated_process_names_separately():
    method = (SKILL / "references/model-audit.md").read_text(encoding="utf-8")
    linked = method.split("## 3. 关联过程", 1)[1].split("## 4.", 1)[0]
    for check in (
        "按实例追溯原过程", "P02", "C06", "基准交换", "基础名称", "处理、标准、路线",
        "模型与参考过程同名时分别检查", "未建模的制造步骤", "分配过程和结果过程",
        "流短描述", "重新生成后要复核", "生成来源不明",
    ):
        assert check in linked


def test_model_rename_guidance_distinguishes_product_from_facility_and_service():
    contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    guidance = contract.split("### 模型意见的定位", 1)[1].split("\n### ", 1)[0]
    rename = next(line for line in guidance.splitlines() if "**模型改名**" in line)
    assert rename.index("M02") < rename.index("基准交换") < rename.index("C06")
    assert "基础名称和技术路线" in rename
    assert "“饮用水”和“膜过滤”" in rename and "避免用“净水厂供水”" in rename
    assert "污水处理服务时保留服务名" in rename
    assert "无需逐字照抄流名" in rename and "基准不明时先核实" in rename


def test_output_contract_checks_feasibility_of_quantity_and_flow_edits():
    contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    guidance = contract.split("### 模型意见的定位", 1)[1].split("### 本地改写稿", 1)[0]
    for phrase in (
        "初装与更换", "是否已在其他过程计入", "参考流属性", "单位组的参考单位",
        "录入界面", "附加属性不等于可填单位", "参考量能否保留",
        "来源中的技术描述不能当作平台流名", "换算公式", "替代依据及影响",
        "不因未检出就要求新建",
    ):
        assert phrase in guidance


def test_opinions_locate_substitutes_without_requiring_edits_to_shared_flows():
    contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    writing = contract.split("### 面向提交者的写法", 1)[1].split("### 本地改写稿", 1)[0]
    for check in (
        "打开位置、完整过程名", "输入或输出特征", "可考虑换成", "（UUIDa1b2c3）",
        "详细推算留在证据型报告", "完整 UUID 和目标版本",
        "同一 UUID 有不同版本", "未核到可用流时不编造编号", "流的创建归属",
        "单独退回或解锁条件", "引用他人已有流或归属不明", "物料平衡", "避免重复计入或强行补差",
    ):
        assert check in writing


def test_opinions_distinguish_documented_scope_service_inputs_and_estimates():
    contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    guidance = contract.split("### 面向提交者的写法", 1)[1].split("### 本地改写稿", 1)[0]
    for phrase in (
        "说明中明确纳入了什么", "清单中实际列了什么", "设备实物还是使用服务",
        "清单已列服务需求与模型已连接供应过程", "避免重复添加服务",
        "项目实测、文献反推和通用参考值",
    ):
        assert phrase in guidance


def test_skill_routes_pass_results_to_draft_only_and_requires_taxonomy_search():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    taxonomy = (SKILL / "references/taxonomy-guide.md").read_text(encoding="utf-8")
    assert "只保存草稿" in skill_text
    assert "不得默认分配" in skill_text
    assert "不得调用 `cmd_review_assign_reviewers`" in platform_ops
    assert "app_review_save_comment_draft" in platform_ops
    assert "必须实际检索" in taxonomy
    assert "记录检索词、命中候选" in taxonomy


def test_classification_findings_must_carry_taxonomy_candidates_to_output():
    process_audit = (SKILL / "references/process-audit.md").read_text(encoding="utf-8")
    output_contract = (SKILL / "references/output-contract.md").read_text(encoding="utf-8")
    assert "检索词、命中候选和未采用候选" in process_audit
    assert "候选分类路径或候选范围" in output_contract
    assert "无法确认唯一候选" in output_contract


def test_platform_operations_define_review_scope_from_dataset_type():
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "范围名称" in platform_ops
    assert "建模信息-数据集类型" in platform_ops
    assert "typeOfDataSet" in platform_ops
    assert "中文名称" in platform_ops
    assert "单元过程，单一操作" in platform_ops


def test_platform_operations_define_process_pass_workflow_and_model_boundary():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "过程数据通过流程" in skill_text
    assert "model-pass-flow" in skill_text
    assert "过程数据通过流程" in platform_ops
    assert "模型数据通过流程" in platform_ops
    assert "不得把模型数据套用过程数据的范围名称" in platform_ops
    assert "app_dataset_create" in platform_ops
    assert "app_review_save_comment_draft" in platform_ops
    assert "重新读取评论" in platform_ops


def test_platform_operations_have_explicit_checkpoints_and_blacklist():
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "STOP/CHECKPOINT" in platform_ops
    assert "禁止动作" in platform_ops
    assert "不得提交审核" in platform_ops
    assert "不得使用非分配审核员账号" in platform_ops
    assert "不得在真实平台使用创建函数探测字段" in platform_ops


def test_linked_rejection_scope_and_partial_failure_handling():
    operations = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    linked = operations.split("### 模型与关联数据一并退回", 1)[1].split("\n## ", 1)[0]
    for phrase in (
        "只授权退回模型时，仅处理模型本身", "按评审 ID 去重", "提交修订",
        "已发布版本", "不能沿共用关系扩大退回范围", "管理员退回原文",
        "部分失败或请求超时时先读回", "不重发整批", "分开记录评审是否驳回、数据是否解锁",
        "不为解锁追加退回", "解锁状态未核实",
    ):
        assert phrase in linked


def test_platform_read_entry_uses_admin_until_draft_writeback():
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "查看待审核队列" in platform_ops
    assert "默认都使用管理员账号 `admin`" in platform_ops
    assert "只有在写回建议" in platform_ops
    assert "`reject`" in platform_ops
    assert "`pass`" in platform_ops


def test_process_pass_workflow_forbids_direct_submit_comment():
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "通过审核" in platform_ops
    assert "不得解释为提交审核意见" in platform_ops
    assert "app_review_submit_comment" in platform_ops
    assert "会从 member 待审核队列移入已审核队列" in platform_ops
    assert "只能使用 app_review_save_comment_draft" in platform_ops


def test_platform_operations_use_reference_compliance_declarations():
    platform_ops = (SKILL / "references/platform-operations.md").read_text(encoding="utf-8")
    assert "0a263660-a557-491a-ab58-bdf6f9222765" in platform_ops
    assert "5 条合规系统声明样板" in platform_ops
    assert "不得简化为单条 ILCD Entry-level" in platform_ops


def test_skill_frontmatter_mentions_process_pass_workflow_trigger():
    skill_text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    header = skill_text.split("---", 2)[1]
    assert "过程数据通过流程" in header
    assert "平台暂存" in header
