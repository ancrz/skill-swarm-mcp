"""Validation suite for SPEC-6: Ephemeral Batch & Sandboxed Code Mode (AEP Spec OM-7)."""

import json
import pytest

from skill_swarm.core.code_mode import (
    execute_batch,
    execute_code_mode,
    project_fields,
    resolve_step_refs,
)
from skill_swarm.server import skill_code_mode, skill_discover


def test_project_fields_dot_paths_and_unresolved():
    data = {
        "status": "OK",
        "output": {
            "version": "1.2.0",
            "registries": ["Skills.sh", "MCP Registry", "Smithery"],
            "nested": {"deep": 42, "extra": "ignored_bloat" * 20},
        },
    }
    projected = project_fields(data, ["status", "version", "output.registries.0", "missing.path"])
    assert projected["status"] == "OK"
    assert projected["version"] == "1.2.0"
    assert projected["output"]["registries"] == ["Skills.sh"]
    assert projected["unresolved_fields"] == ["missing.path"]
    assert "ignored_bloat" not in json.dumps(projected)


def test_resolve_step_refs_prev_and_steps():
    step_outputs = {
        "s1": [{"name": "alpha-skill", "score": 0.9}, {"name": "beta-skill", "score": 0.5}],
        "s2": {"status": "OK", "count": 2},
    }
    prev = step_outputs["s2"]

    params = {
        "name": "$steps.s1.0.name",
        "count": "$prev.count",
        "label": "Found $prev.count items for $steps.s1.1.name",
    }
    resolved = resolve_step_refs(params, step_outputs, prev)
    assert resolved["name"] == "alpha-skill"
    assert resolved["count"] == 2
    assert isinstance(resolved["count"], int)
    assert resolved["label"] == "Found 2 items for beta-skill"


@pytest.mark.asyncio
async def test_execute_batch_with_piping_and_projection():
    async def mock_discover(action="discover", query=None):
        if action == "capabilities":
            return json.dumps({"status": "OK", "version": "1.2.0", "heavy": "x" * 1000})
        return json.dumps([{"name": "target-skill", "relevance_pct": 95.0}])

    async def mock_manage(action, name=None):
        return json.dumps({"status": "OK", "name": name, "installed": True, "details": "y" * 500})

    registry = {"skill_discover": mock_discover, "skill_manage": mock_manage}
    steps = [
        {"id": "s1", "tool": "skill_discover", "params": {"action": "match", "query": "target"}},
        {"id": "s2", "tool": "skill_manage", "params": {"action": "info", "name": "$steps.s1.0.name"}},
    ]

    res = await execute_batch(
        steps=steps,
        tool_registry=registry,
        return_only="last",
        select_fields=["status", "name", "installed"],
    )
    assert res["status"] == "OK"
    assert res["name"] == "target-skill"
    assert res["installed"] is True
    assert res["token_savings_estimate"]["turns_saved"] == 1
    assert res["token_savings_estimate"]["savings_pct"] > 50.0


@pytest.mark.asyncio
async def test_execute_batch_stop_on_error_and_summary():
    async def mock_fail(action="list"):
        return json.dumps({"status": "ERROR", "error": "boom"})

    async def mock_ok(action="list"):
        return json.dumps({"status": "OK"})

    res = await execute_batch(
        steps=[
            {"id": "f1", "tool": "skill_manage", "params": {"action": "list"}},
            {"id": "ok1", "tool": "skill_discover", "params": {"action": "capabilities"}},
        ],
        tool_registry={"skill_manage": mock_fail, "skill_discover": mock_ok},
        return_only="summary",
        stop_on_error=True,
    )
    assert res["status"] == "PARTIAL"
    assert res["all_ok"] is False
    assert res["steps_run"] == 1
    assert len(res["failed_steps"]) == 1
    assert res["failed_steps"][0]["id"] == "f1"


@pytest.mark.asyncio
async def test_execute_code_mode_chaining_and_savings():
    code = """
caps = await discover(action="capabilities")
inv = await manage(action="list")
result = {
    "ver": caps["version"],
    "spec6": caps["resilience_specs"]["SPEC-6"],
    "count": len(inv) if isinstance(inv, list) else 0,
}
"""
    raw_out = await skill_code_mode(code=code)
    parsed = json.loads(raw_out)
    assert parsed["status"] == "OK"
    assert parsed["mode"] == "code"
    assert parsed["calls_executed"] == 2
    assert parsed["output"]["ver"] == "1.2.0"
    assert "OM-7" in parsed["output"]["spec6"]
    assert parsed["token_savings_estimate"]["turns_saved"] == 1
    assert parsed["token_savings_estimate"]["savings_pct"] > 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_code",
    [
        "import os\nresult = os.getcwd()",
        "from pathlib import Path\nresult = str(Path('.'))",
        "result = ().__class__.__bases__",
        "result = open('/etc/passwd').read()",
        "result = eval('1 + 1')",
        "result = __import__('sys').version",
    ],
)
async def test_code_mode_ast_security_blocks_unsafe_code(bad_code):
    res = await execute_code_mode(code=bad_code, tool_registry={})
    assert res["status"] == "SECURITY_BLOCKED"


@pytest.mark.asyncio
async def test_skill_discover_capabilities_advertises_code_mode():
    raw = await skill_discover(action="capabilities")
    data = json.loads(raw)
    assert data["status"] == "OK"
    assert "SPEC-6" in data["resilience_specs"]
    assert "skill_code_mode" in data["tools"]


@pytest.mark.asyncio
async def test_skill_code_mode_param_validation():
    both = json.loads(await skill_code_mode(code="result = 1", steps=[{"id": "a", "tool": "skill_manage"}]))
    assert both["status"] == "PARAM_ERROR"

    neither = json.loads(await skill_code_mode())
    assert neither["status"] == "PARAM_ERROR"
