"""POC 效果验证自动化闭环及交付健康度看板 Agent 的业务领域。"""
from __future__ import annotations

import json
from copy import deepcopy
from typing import Any, Dict, Tuple

from app.agent import AgentError

AGENT_NAME = "poc-health-agent"
BUSINESS_TASK = "POC 效果验证自动化闭环及交付健康度看板：归集用例、判定闭环、计算健康度并生成整改动作"
TARGET_USER = "售前 POC 负责人、交付健康度管理人员、项目复盘负责人"
DECISION_KEYS = ("checks", "blockers", "summary")
REVIEW_KEYS = ("approved", "adjustments", "review_note")

SAMPLE_TASK = {
    "project": "企业智能工作台 POC",
    "poc_goal": "验证剧集排播与收入确认场景端到端可用性",
    "acceptance_targets": {"pass_rate_min": 0.8, "health_min": 75},
    "cases": [
        {"id": "C1", "title": "链路方案生成", "expected": "覆盖五阶段与单据", "actual": "覆盖五阶段与单据", "passed": True, "severity": "high"},
        {"id": "C2", "title": "收入确认口径", "expected": "结算单盖章后确认", "actual": "缺少盖章校验", "passed": False, "severity": "high"},
        {"id": "C3", "title": "回款对账", "expected": "与发票逐笔匹配", "actual": "与发票逐笔匹配", "passed": True, "severity": "medium"},
    ],
    "delivery_signals": {"schedule_slip_days": 2, "open_issues": 1, "customer_feedback": "需补齐盖章校验"},
}
VARIATION = {"delivery_signals": {"schedule_slip_days": 9, "open_issues": 4, "customer_feedback": "多节点阻塞"},
             "acceptance_targets": {"pass_rate_min": 0.9, "health_min": 85}}

SYSTEM_DECISION = """你是 POC 验收与交付健康度专家。必须只输出 JSON 对象，字段：
- checks: 非空数组，每项含 case_id、verdict(pass/fail/needs_evidence)、reason、action
- blockers: 数组，每项含 item、owner、due、mitigation；无阻塞填 [{"item":"无","owner":"无","due":"无","mitigation":"无"}]
- summary: 一句话闭环判断
必须逐条对应给定用例 id，不得凭空增加用例。"""

SYSTEM_REVIEW = """你是交付健康度复核专家。必须只输出 JSON 对象，字段：
- approved: 布尔值
- adjustments: 数组，每项含 case_id、field、new_value、reason；无调整时填 [{"case_id":"无","field":"无","new_value":"无","reason":"判定一致"}]
- review_note: 一句话复核结论
重点核对：失败用例是否被误判为通过、阻塞项是否落到责任人与时限、健康度目标是否可达成。"""


def validate_task(task: Dict[str, Any]):
    if not isinstance(task, dict):
        raise AgentError("BAD_TASK", "任务必须是 JSON 对象", "参照 examples/task.json")
    if not isinstance(task.get("cases"), list) or not task["cases"]:
        raise AgentError("NO_CASES", "cases 须为非空验收用例数组", "至少提供一条 POC 用例与实测记录")
    for c in task["cases"]:
        if not isinstance(c, dict) or not c.get("id"):
            raise AgentError("BAD_CASE", "用例缺 id", "为每条用例补齐 id")
    t = task.get("acceptance_targets") or {}
    if not isinstance(t.get("pass_rate_min"), (int, float)) or not isinstance(t.get("health_min"), (int, float)):
        raise AgentError("BAD_TARGETS", "acceptance_targets 需含 pass_rate_min 与 health_min 数值", "补齐验收阈值")


def decision_prompt(task: Dict[str, Any]) -> Tuple[str, str]:
    return SYSTEM_DECISION, "POC 输入：\n" + json.dumps(task, ensure_ascii=False, indent=2)


def execute_plan(task: Dict[str, Any], decision: Dict[str, Any], store) -> Dict[str, Any]:
    """工具 1：消费模型判定，归集用例结果并核算通过率与健康度。"""
    checks = decision["checks"]
    if not isinstance(checks, list) or not checks:
        raise AgentError("BAD_CHECKS", "checks 须为非空数组", "重新生成用例判定")
    by_id = {c.get("case_id"): c for c in checks if isinstance(c, dict)}
    cases = deepcopy(task["cases"])
    for c in cases:
        verdict = (by_id.get(c["id"]) or {}).get("verdict", "needs_evidence")
        if verdict == "pass" and not c.get("passed"):
            verdict = "needs_evidence"
        c["model_verdict"] = verdict
        c["reason"] = (by_id.get(c["id"]) or {}).get("reason", "")
        c["action"] = (by_id.get(c["id"]) or {}).get("action", "")
    passed = sum(1 for c in cases if c["model_verdict"] == "pass")
    pass_rate = round(passed / len(cases), 4)
    sig = task.get("delivery_signals") or {}
    slip = max(0, int(sig.get("schedule_slip_days") or 0))
    issues = max(0, int(sig.get("open_issues") or 0))
    health = max(0, min(100, round(100 * pass_rate - slip * 2 - issues * 3)))
    blockers = [b for b in (decision.get("blockers") or []) if isinstance(b, dict) and b.get("item") != "无"]
    return {
        "cases": cases,
        "pass_rate": pass_rate,
        "health_score": health,
        "blockers": blockers,
        "summary": decision.get("summary", ""),
        "targets": task["acceptance_targets"],
        "signals": sig,
    }


def review_prompt(task: Dict[str, Any], decision: Dict[str, Any], artifact: Dict[str, Any]) -> Tuple[str, str]:
    return SYSTEM_REVIEW, ("输入：" + json.dumps(task, ensure_ascii=False)
                           + "\n\n判定：" + json.dumps(decision, ensure_ascii=False)
                           + "\n\n健康度对象：" + json.dumps(artifact, ensure_ascii=False))


def apply_review(task: Dict[str, Any], decision: Dict[str, Any], artifact: Dict[str, Any],
                 review: Dict[str, Any], store) -> Dict[str, Any]:
    """工具 2：消费复核决定，生成闭环看板与整改清单。"""
    cases = deepcopy(artifact["cases"])
    applied = []
    for adj in (review.get("adjustments") or []):
        if not isinstance(adj, dict) or adj.get("case_id") == "无":
            continue
        for c in cases:
            if c["id"] == adj.get("case_id") and adj.get("field") in c:
                c[adj["field"]] = adj.get("new_value")
                applied.append({"case_id": c["id"], "field": adj["field"], "reason": adj.get("reason", "")})
    passed = sum(1 for c in cases if c.get("model_verdict") == "pass")
    pass_rate = round(passed / max(1, len(cases)), 4)
    t = artifact["targets"]
    sig = artifact["signals"]
    health = max(0, min(100, round(100 * pass_rate - int(sig.get("schedule_slip_days") or 0) * 2
                                   - int(sig.get("open_issues") or 0) * 3)))
    targets_ok = pass_rate >= float(t["pass_rate_min"]) and health >= float(t["health_min"])
    deliv = {
        "health_dashboard": {
            "project": task["project"], "pass_rate": pass_rate, "health_score": health,
            "targets": t, "targets_met": targets_ok,
            "case_total": len(cases), "case_passed": passed,
            "schedule_slip_days": int(sig.get("schedule_slip_days") or 0),
            "open_issues": int(sig.get("open_issues") or 0),
        },
        "closure_actions": [{"case_id": c["id"], "title": c["title"],
                             "verdict": c["model_verdict"], "action": c.get("action", "")}
                            for c in cases if c["model_verdict"] != "pass"],
        "blockers": artifact["blockers"],
        "review_note": review.get("review_note", ""),
        "approved": bool(review.get("approved")),
    }
    metrics = {
        "case_count": len(cases),
        "passed_case_count": passed,
        "pass_rate": pass_rate,
        "health_score": health,
        "blocker_count": len(artifact["blockers"]),
        "open_action_count": len(deliv["closure_actions"]),
        "targets_met": int(targets_ok),
        "review_adjustments": len(applied),
    }
    return {"deliverables": deliv, "metrics": metrics, "review_note": review.get("review_note", "")}


def render_report(result: Dict[str, Any]) -> str:
    d, m = result["deliverables"], result["metrics"]
    db = d["health_dashboard"]
    lines = ["# " + result["agent"] + " · 交付健康度看板", "",
             "**项目**：" + str(db["project"]),
             "**复核结论**：" + ("通过" if d["approved"] else "需人工复核") + " — " + d["review_note"],
             "", f"**通过率**：{db['pass_rate']:.0%}｜**健康度**：{db['health_score']}/100｜**达标**：{'是' if db['targets_met'] else '否'}",
             "", "## 用例判定", "", "| 用例 | 结论 | 理由 | 整改动作 |", "|---|---|---|---|"]
    for c in result["input"]["cases"]:
        lines.append(f"| {c['id']} {c['title']} | {c.get('model_verdict', '-')} | {c.get('reason','')} | {c.get('action','')} |")
    lines += ["", "## 闭环整改清单", ""]
    for a in d["closure_actions"]:
        lines.append(f"- **{a['case_id']} {a['title']}**：{a['action']}")
    lines += ["", "## 阻塞项", ""]
    for b in d["blockers"]:
        lines.append(f"- {b.get('item')}（责任：{b.get('owner')}，期限：{b.get('due')}）→ {b.get('mitigation')}")
    lines += ["", "## 量化验收指标", "", "```json", json.dumps(m, ensure_ascii=False, indent=2), "```"]
    return "\n".join(lines) + "\n"


def suggested_decision_for_test(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "checks": [{"case_id": c["id"], "verdict": "pass" if c.get("passed") else "needs_evidence",
                    "reason": "基于实测记录", "action": "补齐证据"} for c in task["cases"]],
        "blockers": [{"item": "盖章校验", "owner": "财务对接", "due": "3日内", "mitigation": "增加校验步骤"}],
        "summary": "POC 闭环存在待补证据",
    }
