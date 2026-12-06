from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tiangong_audit.cli import (
    agent_findings_template,
    agent_findings_validate,
    audit_bundle,
    build_parser,
    case_coverage,
    case_list,
    case_status,
    case_update,
    create_case,
    fetch_dataset,
    fetch_tasks,
    list_actions,
    process_pass_flow,
    review_intake,
    review_semantic_review,
    save_result_draft,
    eval_score,
    source_attach_extraction,
    source_claims,
    source_fetch,
    source_resolve,
    submit_result,
    validate_structure,
)

ROOT = Path(__file__).resolve().parents[1]


def test_audit_command_creates_review_bundle():
    with TemporaryDirectory() as temporary:
        output_dir = Path(temporary) / "audit"
        args = Namespace(
            input=str(ROOT / "tests/fixtures/projected-api/process-audit-input-noapproved-projected.json"),
            output_dir=str(output_dir),
        )
        assert audit_bundle(args) == 0
        assert {
            "normalized.json",
            "precheck.json",
            "precheck.md",
            "agent-review-request.md",
        } == {path.name for path in output_dir.iterdir()}
        request = (output_dir / "agent-review-request.md").read_text(encoding="utf-8")
        assert "程序预检不是最终审核结论" in request
        assert "最终审核意见必须合并程序预检中已经成立的问题" in request
        assert "不得因为问题已出现在预检中就在最终退回意见中省略" in request
        assert "process.object.consistency" in request
        assert "process.type.boundary_match" in request
        assert "process.boundary.cutoff_and_exclusions" in request
        assert "process.classification.process_fit" in request
        assert "处理、标准、路线" in request
        assert "上游背景过程" in request
        assert "总质量" in request
        assert "候选分类路径或候选范围" in request
        assert "核实条件" in request


def test_fetch_tasks_selects_admin_queue(monkeypatch, capsys):
    class FakeReviewAPI:
        def __init__(self, client):
            pass

        def get_admin_tasks(self, **kwargs):
            assert kwargs == {"status": "unassigned", "page": 1, "page_size": 10}
            return {"items": [], "total": 0, "page": 1, "page_size": 10}

    monkeypatch.setattr(
        "tiangong_audit.cli.tiangong_api.TiangongAPIClient",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", FakeReviewAPI)

    args = Namespace(
        role="admin",
        status="unassigned",
        page=1,
        page_size=10,
        output=None,
    )
    assert fetch_tasks(args) == 0
    assert '"total": 0' in capsys.readouterr().out


def test_fetch_tasks_uses_member_account_for_member_queue(monkeypatch, capsys):
    class FakeReviewAPI:
        def __init__(self, client):
            assert client == "member-client"

        def get_member_tasks(self, **kwargs):
            assert kwargs == {"status": "pending", "page": 1, "page_size": 10}
            return {"items": [], "total": 0, "page": 1, "page_size": 10}

    def fake_client(*, account_role=None):
        assert account_role == "member"
        return "member-client"

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fake_client)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", FakeReviewAPI)

    args = Namespace(
        role="member",
        account_role=None,
        status=None,
        page=1,
        page_size=10,
        output=None,
    )
    assert fetch_tasks(args) == 0
    assert '"total": 0' in capsys.readouterr().out


def test_fetch_dataset_uses_explicit_account_role(monkeypatch, capsys):
    class FakeDatasetAPI:
        def __init__(self, client):
            assert client == "member-client"

        def resolve_dataset(self, dataset_id, version):
            return {"dataset_type": "process", "data": {"id": dataset_id, "version": version}}

    def fake_client(*, account_role=None):
        assert account_role == "member"
        return "member-client"

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fake_client)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", FakeDatasetAPI)

    args = Namespace(
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="auto",
        account_role="member",
        output=None,
    )
    assert fetch_dataset(args) == 0
    assert '"dataset_type": "process"' in capsys.readouterr().out


def test_intake_review_parser_defaults_to_admin_account():
    args = build_parser().parse_args(["intake-review", "--review-id", "review-1"])

    assert args.account_role == "admin"


def test_fetch_dataset_reads_requested_type(monkeypatch, capsys):
    class FakeDatasetAPI:
        def __init__(self, client):
            pass

        def get_dataset(self, dataset_id, version, dataset_type):
            assert dataset_id == "dataset-1"
            assert version == "01.01.000"
            assert dataset_type.value == "process"
            return {"id": dataset_id, "version": version}

    monkeypatch.setattr(
        "tiangong_audit.cli.tiangong_api.TiangongAPIClient",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", FakeDatasetAPI)

    args = Namespace(
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        output=None,
    )
    assert fetch_dataset(args) == 0
    assert '"id": "dataset-1"' in capsys.readouterr().out


def test_fetch_dataset_auto_resolves_type(monkeypatch, capsys):
    class FakeDatasetAPI:
        def __init__(self, client):
            pass

        def resolve_dataset(self, dataset_id, version):
            return {"dataset_type": "model", "data": {"id": dataset_id, "version": version}}

    monkeypatch.setattr(
        "tiangong_audit.cli.tiangong_api.TiangongAPIClient",
        lambda **kwargs: object(),
    )
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", FakeDatasetAPI)

    args = Namespace(
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="auto",
        output=None,
    )
    assert fetch_dataset(args) == 0
    assert '"dataset_type": "model"' in capsys.readouterr().out


def test_list_actions_defaults_to_save_draft_without_platform_credentials(
    tmp_path, monkeypatch, capsys
):
    for name in (
        "TIANGONG_SUPABASE_URL",
        "TIANGONG_SUPABASE_ANON_KEY",
        "TIANGONG_SUPABASE_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    result_path = tmp_path / "result.json"
    result_path.write_text(
        '{"review_task_id":"review-1","dataset_id":"dataset-1",'
        '"conclusion":"manual_review","summary":"Needs review","findings":[]}',
        encoding="utf-8",
    )

    args = Namespace(result=str(result_path), output=None, format="json")

    assert list_actions(args) == 0
    output = capsys.readouterr().out
    assert '"operation": "save-draft"' in output
    assert '"action_type": "save_comment_draft"' in output
    assert '"action_type": "submit_review_comment"' not in output


def test_list_actions_can_explicitly_list_submit_action(tmp_path, monkeypatch, capsys):
    for name in (
        "TIANGONG_SUPABASE_URL",
        "TIANGONG_SUPABASE_ANON_KEY",
        "TIANGONG_SUPABASE_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(name, raising=False)
    result_path = tmp_path / "result.json"
    result_path.write_text(
        '{"review_task_id":"review-1","dataset_id":"dataset-1",'
        '"conclusion":"approved","summary":"Ready to submit","findings":[]}',
        encoding="utf-8",
    )

    args = Namespace(
        result=str(result_path),
        output=None,
        format="json",
        operation="submit",
    )

    assert list_actions(args) == 0
    output = capsys.readouterr().out
    assert '"operation": "submit"' in output
    assert '"action_type": "submit_review_comment"' in output
    assert '"action_type": "save_comment_draft"' not in output


def test_submit_result_force_requires_explicit_confirm_phrase(tmp_path, monkeypatch, capsys):
    result_path = tmp_path / "result.json"
    result_path.write_text(
        '{"review_task_id":"review-1","dataset_id":"dataset-1",'
        '"conclusion":"approved","summary":"Approved","findings":[]}',
        encoding="utf-8",
    )

    def fail_client(**kwargs):
        raise AssertionError("write client must not be created without explicit confirmation")

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fail_client)

    args = Namespace(
        result=str(result_path),
        output=None,
        force=True,
        confirm_submit=None,
        account_role="member",
    )

    assert submit_result(args) == 1
    assert "--confirm-submit app_review_submit_comment" in capsys.readouterr().err


def test_save_result_draft_dry_run_does_not_create_write_client(tmp_path, monkeypatch, capsys):
    result_path = tmp_path / "result.json"
    result_path.write_text(
        '{"review_task_id":"review-1","dataset_id":"dataset-1",'
        '"conclusion":"rejected","summary":"Needs revision","findings":[]}',
        encoding="utf-8",
    )

    def fail_client(**kwargs):
        raise AssertionError("dry-run must not create a platform client")

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fail_client)

    args = Namespace(
        result=str(result_path),
        review_id=None,
        account_role="reject",
        execute=False,
        output=None,
    )

    assert save_result_draft(args) == 0
    output = capsys.readouterr().out
    assert '"dry_run": true' in output
    assert '"operation": "app_review_save_comment_draft"' in output
    assert '"submitted": false' in output


def _gated_case(tmp_path, monkeypatch, *, conclusion="不通过", complete=True, review_id="review-1"):
    """A local case that satisfies the shared write gate (duplicate check, snapshot, report)."""
    from tiangong_audit.workflows.model_review import dataset_snapshot_sha256
    from tiangong_audit.workflows.semantic_review import (
        SEMANTIC_REVIEW_SCHEMA_VERSION,
        build_platform_result,
    )
    from tiangong_audit.workflows.title_duplicate import check_title_duplicates

    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    assert create_case(
        Namespace(
            case_id=review_id, title="", batch_id="batch-1", dataset_id="dataset-1",
            version="01.01.000", dataset_type="process", name_zh="", name_en="", force=False,
        )
    ) == 0
    case_root = tmp_path / "cases/active" / review_id
    raw = {"processDataSet": {"processInformation": {"dataSetInformation": {
        "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
    }}}}
    row = {"id": "dataset-1", "version": "01.01.000", "json": raw}

    class SearchAPI:
        def search_title(self, dataset_type, language, title):
            return [row]

    def write(relative, value):
        path = case_root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")

    write("snapshots/dataset.raw.json", raw)
    write("snapshots/dataset-row.json", row)
    write("snapshots/title-duplicate-check.json", check_title_duplicates(row, "process", SearchAPI()))
    sha = dataset_snapshot_sha256(raw)
    platform_conclusion = {"通过": "approved", "不通过": "rejected"}.get(conclusion, "manual_review")
    findings = [{
        "rule_id": "process.object.consistency", "severity": "blocking",
        "location": "过程信息 / 名称", "evidence": "名称和技术描述冲突",
        "judgment": "对象不一致", "suggestion": "统一过程对象描述。",
        "source": "agent-review",
    }] if conclusion == "不通过" else []
    semantic = {
        "schema_version": SEMANTIC_REVIEW_SCHEMA_VERSION,
        "review_task_id": review_id, "dataset_id": "dataset-1", "version": "01.01.000",
        "dataset_type": "process", "dataset_snapshot_sha256": sha,
        "conclusion": conclusion, "platform_conclusion": platform_conclusion,
        "summary": {"blocking": len(findings), "advisory": 0, "manual_review": 0, "input_gap": 0},
        "source_consistency": {"conclusion": "一致"},
        "rule_compliance": {"conclusion": "符合规则" if not findings else "不符合规则"},
        "agent_review": {"present": True, "valid": True},
        "audit_completeness": {"complete": complete, "missing": [] if complete else ["core_claims_unverified"]},
        "source_summary": {"artifact_count": 1, "check_count": 1},
        "findings": findings,
        "platform_opinions": [],
        "report_note": "正式审核报告。",
    }
    write("reports/semantic-review.json", semantic)
    result = build_platform_result(semantic)
    write("reports/audit-result.platform.json", result)
    return case_root, case_root / "reports/audit-result.platform.json"


_DEFAULT_LIVE_RAW = {"processDataSet": {"processInformation": {"dataSetInformation": {
    "name": {"baseName": [{"@xml:lang": "zh", "#text": "叶片制造"}]}
}}}}


class _CommentStore:
    """Fake platform task/dataset/comment tables for write-gate & readback tests."""

    def __init__(
        self, *, persist=True, response=None,
        live_dataset_id="dataset-1", live_version="01.01.000", live_raw=None,
        submitted_state_code=1,
    ):
        self.persist = persist
        self.response = response if response is not None else {"ok": True}
        self.live_dataset_id = live_dataset_id
        self.live_version = live_version
        self.live_raw = live_raw if live_raw is not None else _DEFAULT_LIVE_RAW
        self.submitted_state_code = submitted_state_code
        self.rows = []
        self.calls = {}

    def review_api(self, expected_client):
        store = self

        class FakeReviewAPI:
            def __init__(self, client):
                assert client == expected_client

            def get_task(self, task_id):
                store.calls["get_task"] = task_id
                return {
                    "id": task_id, "data_id": store.live_dataset_id, "data_version": store.live_version,
                    "json": {"data": {"table": "processes"}},
                }

            def save_comment_draft(self, task_id, comment):
                store.calls["draft"] = {"task_id": task_id, "comment": comment}
                if store.persist:
                    store.rows = [{"review_id": task_id, "reviewer_id": "user-1", "state_code": 0, "json": comment}]
                return store.response

            def submit_result(self, task_id, result):
                store.calls["submit"] = task_id
                comment = {
                    "conclusion": result.conclusion,
                    "summary": result.summary,
                    "findings": [
                        {
                            "id": f.id, "severity": f.severity.value, "title": f.title,
                            "description": f.description, "evidence": f.evidence,
                            "suggested_fix": f.suggested_fix, "related_field": f.related_field,
                            "tags": f.tags,
                        }
                        for f in result.findings
                    ],
                    "auditor_notes": result.auditor_notes,
                }
                if store.persist:
                    store.rows = [{
                        "review_id": task_id, "reviewer_id": "user-1",
                        "state_code": store.submitted_state_code, "json": comment,
                    }]
                return store.response

            def get_comments(self, task_id, *, scope="mine"):
                return list(store.rows)

        return FakeReviewAPI

    def dataset_api(self, expected_client):
        store = self

        class FakeDatasetAPI:
            def __init__(self, client):
                assert client == expected_client

            def get_process(self, dataset_id, version):
                store.calls["get_process"] = (dataset_id, version)
                return {"id": dataset_id, "version": version, "json": store.live_raw}

            def get_model(self, dataset_id, version):
                store.calls["get_model"] = (dataset_id, version)
                return {"id": dataset_id, "version": version, "json": store.live_raw}

        return FakeDatasetAPI


def _install_platform(monkeypatch, comments, client_name="reject-client", calls=None):
    def fake_client(**kwargs):
        if calls is not None:
            calls["client"] = kwargs
        return client_name

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fake_client)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", comments.review_api(client_name))
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", comments.dataset_api(client_name))
    monkeypatch.setattr("tiangong_audit.cli._get_current_user_id", lambda client: "user-1")


def test_save_result_draft_execute_uses_reject_account(monkeypatch, tmp_path, capsys):
    _, result_path = _gated_case(tmp_path, monkeypatch)
    calls = {}
    comments = _CommentStore()
    _install_platform(monkeypatch, comments, calls=calls)

    args = Namespace(
        result=str(result_path),
        review_id=None,
        batch_id=None,
        account_role="reject",
        execute=True,
        output=None,
    )

    assert save_result_draft(args) == 0
    assert calls["client"] == {"account_role": "reject", "allow_writes": True}
    assert comments.calls["draft"]["task_id"] == "review-1"
    assert comments.calls["draft"]["comment"]["findings"][0]["suggested_fix"] == "统一过程对象描述。"
    output = capsys.readouterr().out
    assert '"submitted": false' in output
    assert '"readback"' in output


def test_save_result_draft_defaults_account_role_from_conclusion(monkeypatch, tmp_path, capsys):
    _, result_path = _gated_case(tmp_path, monkeypatch, conclusion="通过")
    calls = {}
    comments = _CommentStore()
    _install_platform(monkeypatch, comments, client_name="pass-client", calls=calls)

    assert save_result_draft(
        Namespace(
            result=str(result_path),
            review_id=None,
            batch_id=None,
            account_role=None,
            execute=True,
            output=None,
        )
    ) == 0

    assert calls["client"] == {"account_role": "pass", "allow_writes": True}
    assert comments.calls["draft"]["task_id"] == "review-1"
    assert '"account_role": "pass"' in capsys.readouterr().out


def test_save_result_draft_execute_updates_case_and_operation_log(monkeypatch, tmp_path, capsys):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    capsys.readouterr()
    _install_platform(monkeypatch, _CommentStore())

    assert save_result_draft(
        Namespace(
            result=str(result_path),
            review_id=None,
            batch_id="batch-1",
            account_role="reject",
            execute=True,
            output=None,
        )
    ) == 0

    case_json = json.loads((case_root / "case.json").read_text(encoding="utf-8"))
    assert case_json["status"] == "draft_saved"
    assert case_json["platform_state"] == "draft_saved"
    assert case_json["steps"]["platform_written"] is True
    oplog = (case_root / "operations/oplog.jsonl").read_text(encoding="utf-8")
    assert '"operation": "app_review_save_comment_draft"' in oplog
    assert '"status": "completed"' in oplog
    assert '"readback"' in oplog


def _no_client(**kwargs):
    raise AssertionError("write client must not be created when write preconditions fail")


def _draft_args(result_path, **overrides):
    values = dict(result=str(result_path), review_id=None, batch_id=None,
                  account_role="reject", execute=True, output=None)
    values.update(overrides)
    return Namespace(**values)


def test_save_result_draft_rejects_review_id_that_differs_from_result(monkeypatch, tmp_path, capsys):
    _, result_path = _gated_case(tmp_path, monkeypatch)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", _no_client)

    assert save_result_draft(_draft_args(result_path, review_id="review-2")) == 1
    assert "does not match result review_task_id" in capsys.readouterr().err


def test_save_result_draft_requires_local_case_for_execute(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    result_path = tmp_path / "result.json"
    result_path.write_text(json.dumps({
        "review_task_id": "review-9", "dataset_id": "dataset-1", "conclusion": "rejected",
        "summary": "x", "findings": [],
    }), encoding="utf-8")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", _no_client)

    assert save_result_draft(_draft_args(result_path)) == 1
    assert "本地审核案件" in capsys.readouterr().err
    # Dry-run still previews, but reports the unmet preconditions.
    assert save_result_draft(_draft_args(result_path, execute=False)) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["write_preconditions"]["ok"] is False


@pytest.mark.parametrize("breakage, message", [
    ("no_duplicate_check", "题目查重"),
    ("stale_snapshot", "dataset_snapshot_sha256"),
    ("edited_conclusion", "结论与正式审核报告不一致"),
    ("edited_summary", "summary"),
    ("edited_findings", "findings"),
    ("edited_auditor_notes", "auditor_notes"),
    ("legacy_result", "dataset_snapshot_sha256"),
])
def test_save_result_draft_refuses_untraceable_writes(monkeypatch, tmp_path, capsys, breakage, message):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", _no_client)
    result = json.loads(result_path.read_text(encoding="utf-8"))
    if breakage == "no_duplicate_check":
        (case_root / "snapshots/title-duplicate-check.json").unlink()
    elif breakage == "stale_snapshot":
        from tiangong_audit.workflows.title_duplicate import check_title_duplicates

        raw_path = case_root / "snapshots/dataset.raw.json"
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        raw["processDataSet"]["processInformation"]["time"] = {"referenceYear": "2025"}
        raw_path.write_text(json.dumps(raw), encoding="utf-8")
        row = {"id": "dataset-1", "version": "01.01.000", "json": raw}

        class SearchAPI:
            def search_title(self, dataset_type, language, title):
                return [row]

        # The duplicate gate is re-run on the new content, so only the stale
        # report/result binding remains to stop the write.
        (case_root / "snapshots/dataset-row.json").write_text(json.dumps(row), encoding="utf-8")
        (case_root / "snapshots/title-duplicate-check.json").write_text(
            json.dumps(check_title_duplicates(row, "process", SearchAPI())), encoding="utf-8"
        )
    elif breakage == "edited_conclusion":
        result["conclusion"] = "manual_review"
    elif breakage == "edited_summary":
        result["summary"] = {"conclusion_zh": "篡改摘要"}
    elif breakage == "edited_findings":
        result["findings"].append({
            "id": "fabricated_1", "severity": "blocking", "title": "伪造问题",
            "description": "正式报告中不存在", "evidence": "无", "suggested_fix": "无",
            "related_field": "名称", "tags": [],
        })
    elif breakage == "edited_auditor_notes":
        result["auditor_notes"] = "被手工替换的退回意见"
    elif breakage == "legacy_result":
        result.pop("dataset_snapshot_sha256")
    result_path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")

    assert save_result_draft(_draft_args(result_path)) == 1
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("drift_kwargs, message", [
    ({"live_version": "01.02.000"}, "平台任务目标已变更"),
    ({"live_raw": {"processDataSet": {"processInformation": {"time": {"referenceYear": "2026"}}}}}, "平台数据集内容已变化"),
])
def test_draft_and_submit_stop_when_platform_target_drifted(monkeypatch, tmp_path, capsys, drift_kwargs, message):
    _, result_path = _gated_case(tmp_path, monkeypatch)

    draft_store = _CommentStore(**drift_kwargs)
    _install_platform(monkeypatch, draft_store)
    assert save_result_draft(_draft_args(result_path)) == 1
    assert message in capsys.readouterr().err
    assert "draft" not in draft_store.calls

    submit_store = _CommentStore(**drift_kwargs)
    _install_platform(monkeypatch, submit_store, client_name="member-client")
    submit_args = Namespace(result=str(result_path), output=None, force=True,
                            confirm_submit="app_review_submit_comment", account_role="member", batch_id=None)
    assert submit_result(submit_args) == 1
    assert message in capsys.readouterr().err
    assert "submit" not in submit_store.calls


def test_save_result_draft_refuses_approval_without_complete_core_review(monkeypatch, tmp_path, capsys):
    _, result_path = _gated_case(tmp_path, monkeypatch, conclusion="通过", complete=False)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", _no_client)

    assert save_result_draft(_draft_args(result_path, account_role=None)) == 1
    assert "核心审核尚未完成" in capsys.readouterr().err


@pytest.mark.parametrize("comments", [
    _CommentStore(response={"ok": False}),
    _CommentStore(persist=False),
])
def test_save_result_draft_without_verified_readback_is_not_recorded_as_saved(monkeypatch, tmp_path, capsys, comments):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    _install_platform(monkeypatch, comments)

    assert save_result_draft(_draft_args(result_path)) == 1
    assert "could not be verified" in capsys.readouterr().err
    case_json = json.loads((case_root / "case.json").read_text(encoding="utf-8"))
    assert case_json["status"] == "write_unverified"
    assert case_json["steps"]["platform_written"] is False
    assert '"status": "unverified"' in (case_root / "operations/oplog.jsonl").read_text(encoding="utf-8")


def test_submit_result_is_gated_verified_and_logged(monkeypatch, tmp_path, capsys):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    comments = _CommentStore()
    _install_platform(monkeypatch, comments, client_name="member-client")
    args = Namespace(result=str(result_path), output=None, force=True,
                     confirm_submit="app_review_submit_comment", account_role="member", batch_id=None)

    assert submit_result(args) == 0
    case_json = json.loads((case_root / "case.json").read_text(encoding="utf-8"))
    assert case_json["status"] == "submitted"
    oplog = (case_root / "operations/oplog.jsonl").read_text(encoding="utf-8")
    assert '"operation": "app_review_submit_comment"' in oplog and '"status": "completed"' in oplog


@pytest.mark.parametrize("bad_state", [0, None, -1, True, "1"])
def test_submit_result_rejects_non_submitted_state_on_readback(monkeypatch, tmp_path, capsys, bad_state):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    comments = _CommentStore(submitted_state_code=bad_state)
    _install_platform(monkeypatch, comments, client_name="member-client")
    args = Namespace(result=str(result_path), output=None, force=True,
                     confirm_submit="app_review_submit_comment", account_role="member", batch_id=None)

    assert submit_result(args) == 1
    assert "不是有效的已提交状态" in capsys.readouterr().err
    assert json.loads((case_root / "case.json").read_text(encoding="utf-8"))["status"] == "write_unverified"


def test_submit_result_rejects_missing_findings_on_readback(monkeypatch, tmp_path, capsys):
    case_root, result_path = _gated_case(tmp_path, monkeypatch)
    result = json.loads(result_path.read_text(encoding="utf-8"))
    comments = _CommentStore(persist=False)
    comments.rows = [{
        "review_id": "review-1", "reviewer_id": "user-1", "state_code": 1,
        "json": {"conclusion": result["conclusion"], "summary": result["summary"]},
    }]
    _install_platform(monkeypatch, comments, client_name="member-client")
    args = Namespace(result=str(result_path), output=None, force=True,
                     confirm_submit="app_review_submit_comment", account_role="member", batch_id=None)

    assert submit_result(args) == 1
    assert "findings" in capsys.readouterr().err
    assert json.loads((case_root / "case.json").read_text(encoding="utf-8"))["status"] == "write_unverified"


def test_submit_result_refuses_mismatched_case(monkeypatch, tmp_path, capsys):
    _, result_path = _gated_case(tmp_path, monkeypatch)
    result = json.loads(result_path.read_text(encoding="utf-8"))
    result["dataset_id"] = "other-dataset"
    result_path.write_text(json.dumps(result), encoding="utf-8")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", _no_client)
    args = Namespace(result=str(result_path), output=None, force=True,
                     confirm_submit="app_review_submit_comment", account_role="member", batch_id=None)

    assert submit_result(args) == 1
    assert "dataset_id" in capsys.readouterr().err


@pytest.mark.parametrize("conclusion, human, expected_code", [
    ("不通过", None, 1),
    ("不通过", "审核员甲", 0),
    ("通过", None, 0),
])
def test_process_pass_flow_execute_requires_pass_basis(monkeypatch, tmp_path, capsys, conclusion, human, expected_code):
    _gated_case(tmp_path, monkeypatch, conclusion=conclusion)

    class FakeWorkflow:
        def __init__(self, **kwargs):
            pass

        def execute(self, review_id, output_dir, *, execute, expected=None):
            return {"task_id": review_id}

    monkeypatch.setattr("tiangong_audit.cli.ProcessPassWorkflow", FakeWorkflow)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", lambda **kwargs: "pass-client")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", lambda client: "review-api")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", lambda client: "dataset-api")
    monkeypatch.setattr("tiangong_audit.cli._get_current_user_id", lambda client: "reviewer-1")

    code = process_pass_flow(Namespace(
        review_id="review-1", batch_id=None, output_dir=str(tmp_path / "out"), account_role="pass",
        execute=True, output=None, human_confirmed_pass=human,
    ))
    assert code == expected_code
    captured = capsys.readouterr()
    if human:
        assert "human_confirmed_pass:审核员甲" in captured.out
    if expected_code:
        assert "不能写入通过结论" in captured.err


def test_validate_structure_writes_tidas_enhanced_result(tmp_path, monkeypatch, capsys):
    input_path = tmp_path / "dataset.json"
    input_path.write_text('{"processDataSet": {"processInformation": {}}}', encoding="utf-8")

    def fake_validate(payload, *, entity_type, mode, include_warnings, timeout):
        assert payload == {"processDataSet": {"processInformation": {}}}
        assert entity_type == "process"
        assert mode == "weak"
        assert include_warnings is True
        assert timeout == 15
        return {
            "success": False,
            "mode": "weak",
            "validationIssues": [{"code": "required_missing", "path": ["name"]}],
        }

    monkeypatch.setattr("tiangong_audit.cli.validate_enhanced", fake_validate)

    args = Namespace(
        input=str(input_path),
        output=None,
        entity_type="process",
        mode="weak",
        include_warnings=True,
        timeout=15,
        fail_on_error=True,
    )

    assert validate_structure(args) == 1
    output = capsys.readouterr().out
    assert '"success": false' in output
    assert '"required_missing"' in output


def test_process_pass_flow_cli_runs_workflow(monkeypatch, tmp_path, capsys):
    _gated_case(tmp_path, monkeypatch, conclusion="通过")
    calls = {}

    class FakeWorkflow:
        def __init__(self, **kwargs):
            calls["init"] = kwargs

        def execute(self, review_id, output_dir, *, execute, expected=None):
            calls["execute"] = {
                "review_id": review_id,
                "output_dir": output_dir,
                "execute": execute,
                "expected": expected,
            }
            return {
                "task_id": review_id,
                "source_id": "source-1",
                "comment_state_code": 0,
            }

    monkeypatch.setattr("tiangong_audit.cli.ProcessPassWorkflow", FakeWorkflow)
    def fake_client(**kwargs):
        assert kwargs["account_role"] == "pass"
        return "pass-client"

    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.TiangongAPIClient", fake_client)
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", lambda client: "review-api")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", lambda client: "dataset-api")
    monkeypatch.setattr("tiangong_audit.cli._get_current_user_id", lambda client: "reviewer-1")

    args = Namespace(
        review_id="review-1",
        output_dir=str(tmp_path / "out"),
        account_role="pass",
        execute=True,
    )

    assert process_pass_flow(args) == 0
    assert calls["init"]["client"] == "pass-client"
    assert calls["init"]["review_api"] == "review-api"
    assert calls["init"]["dataset_api"] == "dataset-api"
    assert calls["init"]["current_user_id"] == "reviewer-1"
    assert calls["execute"]["review_id"] == "review-1"
    assert calls["execute"]["output_dir"] == tmp_path / "out"
    assert calls["execute"]["execute"] is True
    assert calls["execute"]["expected"]["dataset_id"] == "dataset-1"
    assert calls["execute"]["expected"]["version"] == "01.01.000"
    assert len(calls["execute"]["expected"]["dataset_snapshot_sha256"]) == 64
    output = capsys.readouterr().out
    assert '"source_id": "source-1"' in output
    assert '"write_basis": "semantic_review_report"' in output


def test_process_pass_flow_defaults_to_case_operations_dir(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    assert create_case(
        Namespace(
            case_id="review-1",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-1",
            version="01.01.000",
            dataset_type="process",
            name_zh="",
            name_en="",
            force=False,
        )
    ) == 0
    capsys.readouterr()
    calls = {}

    class FakeWorkflow:
        def __init__(self, **kwargs):
            pass

        def execute(self, review_id, output_dir, *, execute, expected=None):
            calls["output_dir"] = output_dir
            calls["execute"] = execute
            calls["expected"] = expected
            return {"task_id": review_id, "dry_run": True}

    monkeypatch.setattr("tiangong_audit.cli.ProcessPassWorkflow", FakeWorkflow)
    monkeypatch.setattr(
        "tiangong_audit.cli.tiangong_api.TiangongAPIClient",
        lambda **kwargs: "pass-client",
    )
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.ReviewAPI", lambda client: "review-api")
    monkeypatch.setattr("tiangong_audit.cli.tiangong_api.DatasetAPI", lambda client: "dataset-api")
    monkeypatch.setattr("tiangong_audit.cli._get_current_user_id", lambda client: "reviewer-1")

    # Dry-run prepares payloads without the write gate.
    assert process_pass_flow(
        Namespace(
            review_id="review-1",
            batch_id="batch-1",
            output_dir=None,
            account_role="pass",
            execute=False,
            output=None,
        )
    ) == 0

    assert calls["output_dir"] == (
        tmp_path / "cases/active/review-1/operations/process-pass"
    )
    assert calls["execute"] is False
    assert calls["expected"] is None
    oplog = (
        tmp_path / "cases/active/review-1/operations/oplog.jsonl"
    ).read_text(encoding="utf-8")
    assert '"operation": "process_pass_flow"' in oplog
    assert '"status": "dry_run"' in oplog


def test_case_cli_uses_canonical_case_store(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    args = Namespace(
        case_id="review-1",
        title="自来水生产",
        batch_id="batch-1",
        dataset_id="dataset-1",
        version="01.01.000",
        dataset_type="process",
        name_zh="",
        name_en="Tap water production",
        force=False,
    )

    assert create_case(args) == 0
    assert (tmp_path / "cases/index.jsonl").exists()

    list_args = Namespace(status=None, format="jsonl", output=None)
    assert case_list(list_args) == 0
    assert '"review_id": "review-1"' in capsys.readouterr().out

    status_args = Namespace(review_id="review-1", batch_id=None, output=None)
    assert case_status(status_args) == 0
    assert '"dataset_id": "dataset-1"' in capsys.readouterr().out

    update_args = Namespace(
        review_id="review-1",
        batch_id=None,
        status="reported",
        conclusion="通过",
        platform_state="drafted",
        report="active/review-1/reports/audit-report.md",
        set_step=["reported"],
        clear_step=[],
        output=None,
    )
    assert case_update(update_args) == 0
    assert '"reported": true' in capsys.readouterr().out

    list_reported_args = Namespace(status="reported", format="jsonl", output=None)
    assert case_list(list_reported_args) == 0
    assert '"status": "reported"' in capsys.readouterr().out


def test_case_coverage_compares_queue_snapshot_with_local_cases(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    assert create_case(
        Namespace(
            case_id="review-1",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-1",
            version="01.01.000",
            dataset_type="process",
            name_zh="已写草稿数据",
            name_en="",
            force=False,
        )
    ) == 0
    assert create_case(
        Namespace(
            case_id="review-2",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-2",
            version="01.01.000",
            dataset_type="process",
            name_zh="只完成 intake 数据",
            name_en="",
            force=False,
        )
    ) == 0
    capsys.readouterr()

    assert case_update(
        Namespace(
            review_id="review-1",
            batch_id="batch-1",
            status="draft_saved",
            conclusion="rejected",
            platform_state="draft_saved",
            report="active/review-1/reports/audit-result.platform.json",
            set_step=["reported", "platform_written"],
            clear_step=[],
            output=None,
        )
    ) == 0
    assert case_update(
        Namespace(
            review_id="review-2",
            batch_id="batch-1",
            status="intake_completed",
            conclusion=None,
            platform_state=None,
            report=None,
            set_step=["fetched", "normalized", "prechecked"],
            clear_step=[],
            output=None,
        )
    ) == 0
    capsys.readouterr()

    queue_path = tmp_path / "queue.json"
    queue_path.write_text(
        json.dumps(
            {
                "total": 3,
                "items": [
                    {
                        "id": "review-1",
                        "data_id": "dataset-1",
                        "data_version": "01.01.000",
                        "state_code": 1,
                    },
                    {
                        "id": "review-2",
                        "data_id": "dataset-2",
                        "data_version": "01.01.000",
                        "state_code": 1,
                    },
                    {
                        "id": "review-3",
                        "data_id": "dataset-3",
                        "data_version": "01.01.000",
                        "state_code": 1,
                        "json": {
                            "data": {
                                "name": {
                                    "baseName": [
                                        {"@xml:lang": "zh", "#text": "未开始数据"}
                                    ]
                                }
                            }
                        },
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert case_coverage(
        Namespace(queue=str(queue_path), format="json", output=None)
    ) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["summary"] == {
        "draft_saved": 1,
        "intake_completed": 1,
        "not_started": 1,
    }
    assert output["items"][0]["reviewed"] is True
    assert output["items"][1]["next_step"] == "run semantic review and prepare report"
    assert output["items"][2]["name_zh"] == "未开始数据"


def test_source_cli_resolves_fetches_and_verifies_local_source(tmp_path, capsys):
    source_file = tmp_path / "report.txt"
    source_file.write_text("# Page 1\n\nReference year: 2021.", encoding="utf-8")
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(
        '{"referenceToDataSource":{"@type":"source data set",'
        f'"@refObjectId":"source-1","@uri":"{source_file}"}}}}',
        encoding="utf-8",
    )

    assert source_resolve(Namespace(input=str(dataset_path), output=None)) == 0
    assert '"source_id": "source-1"' in capsys.readouterr().out

    output_dir = tmp_path / "sources"
    assert source_fetch(Namespace(input=str(dataset_path), output_dir=str(output_dir), output=None)) == 0
    fetch_output = capsys.readouterr().out
    assert '"source_count": 1' in fetch_output
    extracted = output_dir / "source-001/extracted.md"
    assert extracted.exists()

    assert '"check_count": 0' in fetch_output


def test_source_claims_cli_generates_claim_json(tmp_path, capsys):
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(
        json.dumps(
            {
                "processDataSet": {
                    "processInformation": {
                        "dataSetInformation": {
                            "name": {
                                "baseName": [
                                    {
                                        "@xml:lang": "en",
                                        "#text": "Monocrystalline silicon rod",
                                    }
                                ]
                            }
                        },
                        "time": {"referenceYear": "2021"},
                    },
                    "exchanges": {
                        "exchange": [
                            {
                                "exchangeDirection": "Input",
                                "meanAmount": "1.25",
                                "referenceToFlowDataSet": {
                                    "common:shortDescription": {
                                        "@xml:lang": "en",
                                        "#text": "Electricity, medium voltage",
                                    }
                                },
                            },
                            {
                                "exchangeDirection": "Output",
                                "resultingAmount": "1",
                                "referenceToFlowDataSet": {
                                    "common:shortDescription": {
                                        "@xml:lang": "en",
                                        "#text": "Monocrystalline silicon rod",
                                    }
                                },
                            },
                        ]
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    assert source_claims(Namespace(input=str(dataset_path), output=None)) == 0

    output = capsys.readouterr().out
    claims = json.loads(output)
    assert claims["process.name.en"] == "Monocrystalline silicon rod"
    assert claims["process.time.referenceYear"] == "2021"
    assert claims["process.exchange.input.1.name.en"] == "Electricity, medium voltage"
    assert claims["process.exchange.input.1.amount"] == "1.25"
    assert claims["process.exchange.output.1.name.en"] == "Monocrystalline silicon rod"


def test_review_intake_cli_delegates_to_workflow(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)

    def fake_intake(review_id, **kwargs):
        assert review_id == "review-1"
        assert kwargs["root"] == tmp_path
        assert kwargs["account_role"] == "member"
        assert kwargs["batch_id"] == "batch-1"
        return {"review_id": review_id, "case_dir": "active/review-1"}

    monkeypatch.setattr("tiangong_audit.cli.intake_review", fake_intake)

    assert review_intake(
        Namespace(
            review_id="review-1",
            account_role="member",
            batch_id="batch-1",
            output=None,
        )
    ) == 0
    assert '"case_dir": "active/review-1"' in capsys.readouterr().out


def test_semantic_review_cli_delegates_to_workflow(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)

    def fake_semantic_review(review_id, **kwargs):
        assert review_id == "review-1"
        assert kwargs["root"] == tmp_path
        assert kwargs["batch_id"] == "batch-1"
        return {
            "review_id": review_id,
            "conclusion": "不通过",
            "outputs": {"audit_result_platform": "active/review-1/reports/audit-result.platform.json"},
        }

    monkeypatch.setattr("tiangong_audit.cli.semantic_review", fake_semantic_review)

    assert review_semantic_review(
        Namespace(review_id="review-1", batch_id="batch-1", output=None)
    ) == 0

    output = capsys.readouterr().out
    assert '"conclusion": "不通过"' in output
    assert "audit-result.platform.json" in output


def test_source_fetch_updates_case_manifest_without_semantic_verification(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    source_file = tmp_path / "report.txt"
    source_file.write_text("# Page 1\n\nBoundary: gate-to-gate.", encoding="utf-8")
    dataset_path = tmp_path / "dataset.json"
    dataset_path.write_text(
        '{"referenceToDataSource":{"@type":"source data set",'
        f'"@refObjectId":"source-1","@uri":"{source_file}"}}}}',
        encoding="utf-8",
    )
    assert create_case(
        Namespace(
            case_id="review-1",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-1",
            version="01.01.000",
            dataset_type="process",
            name_zh="",
            name_en="",
            force=False,
        )
    ) == 0
    capsys.readouterr()

    assert source_fetch(
        Namespace(
            input=str(dataset_path),
            output_dir=None,
            review_id="review-1",
            batch_id=None,
            external_doc_base_url=None,
            output=None,
        )
    ) == 0
    assert (tmp_path / "cases/active/review-1/sources/source-001/extracted.md").exists()
    capsys.readouterr()

    assert case_status(Namespace(review_id="review-1", batch_id=None, output=None)) == 0
    status = capsys.readouterr().out
    assert '"sources_resolved": true' in status
    assert '"sources_downloaded": true' in status
    assert '"source_verified": false' in status


def test_agent_findings_template_and_validate_roundtrip(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    assert create_case(
        Namespace(
            case_id="review-1",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-1",
            version="01.01.000",
            dataset_type="process",
            name_zh="",
            name_en="",
            force=False,
        )
    ) == 0
    capsys.readouterr()

    assert agent_findings_template(
        Namespace(review_id="review-1", batch_id="batch-1", force=False)
    ) == 0
    findings_path = tmp_path / "cases/active/review-1/agent-review/agent-findings.json"
    assert findings_path.exists()
    # Refuses to overwrite without --force.
    assert agent_findings_template(
        Namespace(review_id="review-1", batch_id="batch-1", force=False)
    ) == 1
    capsys.readouterr()

    # Unfilled template must fail contract validation.
    assert agent_findings_validate(
        Namespace(review_id="review-1", batch_id="batch-1", input=None, dataset_type=None)
    ) == 1
    capsys.readouterr()

    payload = json.loads(findings_path.read_text(encoding="utf-8"))
    payload["reviewed_by"] = "agent"
    for review in payload["rule_reviews"]:
        review.update(
            {
                "verdict": "pass",
                "evidence": "字段与 source 摘录一致。",
                "evidence_refs": ["sources/source-001/extracted.md:p3"],
            }
        )
    findings_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    source = findings_path.parent.parent / "sources/source-001/extracted.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Page 3\n字段与 source 摘录一致。")
    assert agent_findings_validate(
        Namespace(review_id="review-1", batch_id="batch-1", input=None, dataset_type=None)
    ) == 0
    assert "passed" in capsys.readouterr().out


def test_source_attach_extraction_cli_updates_manifest(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr("tiangong_audit.cli.ROOT", tmp_path)
    assert create_case(
        Namespace(
            case_id="review-1",
            title="",
            batch_id="batch-1",
            dataset_id="dataset-1",
            version="01.01.000",
            dataset_type="process",
            name_zh="",
            name_en="",
            force=False,
        )
    ) == 0
    capsys.readouterr()
    source_dir = tmp_path / "cases/active/review-1/sources/source-001"
    source_dir.mkdir(parents=True, exist_ok=True)
    (source_dir / "manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "tiangong-audit-source-v1",
                "ref": {"source_id": "source-1"},
                "status": "extracted",
                "extracted_text_path": "extracted.md",
            }
        ),
        encoding="utf-8",
    )
    (source_dir / "extracted.md").write_text("basic text", encoding="utf-8")
    fulltext = tmp_path / "fulltext.md"
    fulltext.write_text("image-aware fulltext", encoding="utf-8")

    assert source_attach_extraction(
        Namespace(
            review_id="review-1",
            batch_id="batch-1",
            source_dir="source-001",
            extracted_text=str(fulltext),
            method="document-granular-decompose",
            output=None,
        )
    ) == 0
    output = capsys.readouterr().out
    assert "document-granular-decompose" in output
    assert (source_dir / "extracted.md").read_text(encoding="utf-8") == "image-aware fulltext"


def test_eval_score_cli_fails_under_coverage_threshold(tmp_path, capsys):
    result_path = tmp_path / "result.json"
    result_path.write_text(
        json.dumps({"conclusion": "通过", "findings": []}, ensure_ascii=False),
        encoding="utf-8",
    )
    exit_code = eval_score(
        Namespace(
            case_id="hc-heavy-naphtha-not-approved",
            result=str(result_path),
            evals=None,
            fail_under=0.5,
            require_conclusion_match=True,
            output=None,
        )
    )
    assert exit_code == 1
    captured = capsys.readouterr()
    assert "conclusion mismatch" in captured.err
    assert "coverage" in captured.err


def test_new_subcommands_are_registered():
    parser = build_parser()
    args = parser.parse_args(
        [
            "agent-findings",
            "validate",
            "--input",
            "some.json",
            "--dataset-type",
            "process",
        ]
    )
    assert args.func is agent_findings_validate
    args = parser.parse_args(
        [
            "source",
            "attach-extraction",
            "--review-id",
            "r1",
            "--source-dir",
            "source-001",
            "--extracted-text",
            "full.md",
        ]
    )
    assert args.func is source_attach_extraction
    args = parser.parse_args(
        ["eval", "score", "--case-id", "c1", "--result", "r.json"]
    )
    assert args.func is eval_score


def test_attach_extraction_cli_forwards_optional_bundle(monkeypatch, tmp_path):
    received = {}

    def attach(review_id, **kwargs):
        received.update(kwargs)
        return {"review_id": review_id}

    monkeypatch.setattr("tiangong_audit.cli.attach_extraction", attach)
    parser = build_parser()
    args = parser.parse_args([
        "source", "attach-extraction", "--review-id", "r", "--source-dir", "source-001",
        "--extracted-text", str(tmp_path / "extracted.md"), "--extraction-dir", str(tmp_path),
    ])
    assert args.func(args) == 0
    assert received["extraction_dir"] == tmp_path
    assert received["extracted_text"] == tmp_path / "extracted.md"
    with pytest.raises(SystemExit):
        parser.parse_args(["source", "attach-extraction", "--review-id", "r",
            "--source-dir", "source-001", "--extraction-dir", str(tmp_path)])


def test_agent_validate_input_distinguishes_structure_and_case_evidence(tmp_path, capsys):
    from tiangong_audit.contracts.agent_review import new_agent_findings_template
    payload = new_agent_findings_template(review_id='review-1', dataset_id='dataset-1', dataset_type='process')
    payload['reviewed_by'] = 'agent'
    for item in payload['rule_reviews']:
        item.update(verdict='pass', evidence='字段证据', evidence_refs=['missing.json#/field'])
    path = tmp_path / 'agent.json'
    path.write_text(json.dumps(payload))
    args = Namespace(input=str(path), review_id=None, batch_id=None, dataset_type='process', case_root=None)
    assert agent_findings_validate(args) == 0
    assert 'structure only' in capsys.readouterr().out.lower()
    args.case_root = str(tmp_path)
    assert agent_findings_validate(args) == 1
    assert 'missing' in capsys.readouterr().err


def test_gate_related_subcommands_are_registered():
    from tiangong_audit.cli import source_resolve_related, model_pass_flow

    parser = build_parser()
    args = parser.parse_args([
        "source", "resolve-related", "--review-id", "r1", "--source-dir", "source-001",
        "--reference", "Supplementary Table S8", "--status", "unavailable",
        "--judgment", "出版商不提供", "--affected-field", "process.time.referenceYear",
    ])
    assert args.func is source_resolve_related
    assert args.affected_field == ["process.time.referenceYear"]
    args = parser.parse_args(["model-pass-flow", "--review-id", "r1", "--human-confirmed-pass", "审核员甲"])
    assert args.func is model_pass_flow and args.human_confirmed_pass == "审核员甲"
    args = parser.parse_args(["submit-result", "--result", "r.json", "--batch-id", "b1"])
    assert args.batch_id == "b1"


def test_case_coverage_distinguishes_incomplete_and_unverified_states():
    from tiangong_audit.cli import _audit_state, _next_step

    assert _audit_state({"status": "reported_incomplete"}, {"steps": {}}) == "reported_incomplete"
    assert _audit_state({"status": "write_unverified"}, {"steps": {}}) == "write_unverified"
    assert "close core review gaps" in _next_step("reported_incomplete")
    assert "read back" in _next_step("write_unverified")
