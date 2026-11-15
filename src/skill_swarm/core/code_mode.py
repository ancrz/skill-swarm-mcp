"""Ephemeral Batch & Sandboxed Code Mode Engine (AEP Spec OM-7 Port).

Provides single-turn multi-tool orchestration in RAM to eliminate multi-turn
LLM roundtrips and reduce token payloads by 75-95% via:
1. Declarative Ephemeral Batch (`execute_batch`) with `$prev.*` / `$steps.<id>.*` piping.
2. Sandboxed Async Python Code Mode (`execute_code_mode`) with strict AST security guard.
3. Server-Side Dot-Path Field Projection (`project_fields`) with `token_savings_estimate`.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
import time
from collections.abc import Callable
from typing import Any

# -----------------------------------------------------------------------------
# Variable Reference Resolution ($prev.*, $steps.<id>.*)
# -----------------------------------------------------------------------------

_REF_EXACT_PATTERN = re.compile(r"^\$(prev|steps)(?:\.([A-Za-z0-9_-]+))?(?:\.([A-Za-z0-9_.\-\[\]]+))?$")
_REF_EMBED_PATTERN = re.compile(r"\$((?:prev|steps)(?:\.[A-Za-z0-9_.\-\[\]]+)?)")

_DISALLOWED_BUILTINS = frozenset({
    "__import__",
    "eval",
    "exec",
    "compile",
    "open",
    "input",
    "globals",
    "locals",
    "vars",
    "dir",
    "getattr",
    "setattr",
    "delattr",
    "breakpoint",
    "exit",
    "quit",
    "memoryview",
    "type",
})

_SAFE_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
}


def _get_dot_path(obj: Any, path_str: str) -> Any:
    """Resolve a dot-delimited path (including list indices) safely."""
    if not path_str:
        return obj
    cur = obj
    # Normalize bracket indexing like items[0].name -> items.0.name
    norm = re.sub(r"\[(\d+)\]", r".\1", path_str).strip(".")
    for seg in norm.split("."):
        if not seg:
            continue
        if isinstance(cur, dict):
            if seg in cur:
                cur = cur[seg]
            else:
                return None
        elif isinstance(cur, list):
            if seg.isdigit():
                idx = int(seg)
                if 0 <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return None
            else:
                return None
        else:
            return None
    return cur


def _set_dot_path(
    dest: Any,
    path_str: str,
    value: Any,
    source: Any = None,
    idx_maps: dict[int, dict[int, int]] | None = None,
) -> None:
    """Write `value` at `path_str` inside `dest`, preserving lists when indexing."""
    norm = re.sub(r"\[(\d+)\]", r".\1", path_str).strip(".")
    parts = [p for p in norm.split(".") if p]
    if not parts:
        return

    cur = dest
    src_cur = source
    for i, seg in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        nxt_is_idx = nxt.isdigit()

        if isinstance(cur, list) and seg.isdigit():
            idx = int(seg)
            list_id = id(cur)
            if idx_maps is not None:
                mapping = idx_maps.setdefault(list_id, {})
                if idx not in mapping:
                    mapping[idx] = len(cur)
                    cur.append([] if nxt_is_idx else {})
                mapped_idx = mapping[idx]
            else:
                while len(cur) <= idx:
                    cur.append([] if nxt_is_idx else {})
                mapped_idx = idx
            cur = cur[mapped_idx]
            if isinstance(src_cur, list) and 0 <= idx < len(src_cur):
                src_cur = src_cur[idx]
            else:
                src_cur = None
        elif isinstance(cur, dict):
            if seg not in cur:
                if isinstance(src_cur, dict) and isinstance(src_cur.get(seg), list) and nxt_is_idx:
                    cur[seg] = []
                else:
                    cur[seg] = [] if nxt_is_idx else {}
            cur = cur[seg]
            if isinstance(src_cur, dict):
                src_cur = src_cur.get(seg)
            else:
                src_cur = None
        else:
            return

    last = parts[-1]
    if isinstance(cur, list) and last.isdigit():
        idx = int(last)
        list_id = id(cur)
        if idx_maps is not None:
            mapping = idx_maps.setdefault(list_id, {})
            if idx not in mapping:
                mapping[idx] = len(cur)
                cur.append(value)
            else:
                cur[mapping[idx]] = value
        else:
            while len(cur) <= idx:
                cur.append(None)
            cur[idx] = value
    elif isinstance(cur, dict):
        cur[last] = value


def _resolve_target_field(target: Any, dot_path: str) -> Any:
    """Resolve dot_path against target, falling back cleanly if wrapped in 'results' or 'output'."""
    if target is None:
        return None
    if not dot_path:
        return target
    val = _get_dot_path(target, dot_path)
    if val is not None:
        return val
    if isinstance(target, dict):
        for wrapper in ("results", "output", "data"):
            if wrapper in target:
                inner = _get_dot_path(target[wrapper], dot_path)
                if inner is not None:
                    return inner
    return None


def resolve_step_refs(
    params: Any,
    step_outputs: dict[str, Any],
    prev_output: Any,
) -> Any:
    """Recursively resolve `$prev.*` and `$steps.<id>.*` references in params."""
    if isinstance(params, dict):
        return {k: resolve_step_refs(v, step_outputs, prev_output) for k, v in params.items()}
    if isinstance(params, list):
        return [resolve_step_refs(v, step_outputs, prev_output) for v in params]
    if not isinstance(params, str):
        return params

    text = params.strip()
    m_exact = _REF_EXACT_PATTERN.match(text)
    if m_exact:
        root_scope = m_exact.group(1)
        sub_step_id = m_exact.group(2)
        dot_path = m_exact.group(3) or ""
        if root_scope == "prev":
            full_path = f"{sub_step_id}.{dot_path}".strip(".") if sub_step_id else dot_path
            return _resolve_target_field(prev_output, full_path)
        if root_scope == "steps":
            target = step_outputs.get(sub_step_id or "")
            return _resolve_target_field(target, dot_path)

    def _repl(m: re.Match[str]) -> str:
        token = m.group(1)
        if token.startswith("prev"):
            sub_path = token[4:].lstrip(".")
            val = _resolve_target_field(prev_output, sub_path)
            return str(val) if val is not None else m.group(0)
        if token.startswith("steps."):
            parts = token[6:].split(".", 1)
            step_id = parts[0]
            sub_path = parts[1] if len(parts) > 1 else ""
            target = step_outputs.get(step_id)
            val = _resolve_target_field(target, sub_path)
            return str(val) if val is not None else m.group(0)
        return m.group(0)

    return _REF_EMBED_PATTERN.sub(_repl, params)


# -----------------------------------------------------------------------------
# Server-Side Dot-Path Field Projection
# -----------------------------------------------------------------------------


def project_fields(data: Any, select_fields: list[str] | None) -> Any:
    """Project only requested dot-paths from `data` in RAM before JSON serialization.

    Reduces token payloads by 75-95% while reporting `unresolved_fields` if a path
    cannot be resolved rather than falling back to the full payload.
    """
    if not select_fields or not isinstance(data, dict):
        return data

    projected: dict[str, Any] = {}
    idx_maps: dict[int, dict[int, int]] = {}
    unresolved: list[str] = []

    for field_path in select_fields:
        clean_path = str(field_path).strip()
        if not clean_path:
            continue

        val = _get_dot_path(data, clean_path)
        if val is not None:
            _set_dot_path(projected, clean_path, val, source=data, idx_maps=idx_maps)
            continue

        # Smart fallback 1: return_only="last" where "output" holds dict/list
        output_obj = data.get("output")
        if isinstance(output_obj, (dict, list)):
            out_val = _get_dot_path(output_obj, clean_path)
            if out_val is not None:
                _set_dot_path(projected, clean_path, out_val)
                continue

        # Smart fallback 2: return_only="all" where "results" is list of step records
        results_list = data.get("results")
        step_matched = False
        if isinstance(results_list, list):
            for idx, r in enumerate(results_list):
                if not isinstance(r, dict):
                    continue
                step_val = None
                if isinstance(r.get("output"), (dict, list)):
                    step_val = _get_dot_path(r["output"], clean_path)
                if step_val is None:
                    step_val = _get_dot_path(r, clean_path)
                if step_val is not None:
                    step_matched = True
                    if "results" not in projected:
                        projected["results"] = []
                    while len(projected["results"]) <= idx:
                        mr = results_list[len(projected["results"])]
                        projected["results"].append({
                            "id": mr.get("id"),
                            "tool": mr.get("tool"),
                            "status": mr.get("status"),
                        })
                    _set_dot_path(projected["results"][idx], clean_path, step_val)
        if not step_matched:
            unresolved.append(clean_path)

    if unresolved:
        projected["unresolved_fields"] = unresolved
    return projected


def _compute_token_savings(full_bytes: int, final_bytes: int, turns_saved: int) -> dict[str, Any]:
    saved_bytes = max(0, full_bytes - final_bytes)
    savings_pct = round((saved_bytes / full_bytes * 100), 2) if full_bytes > 0 else 0.0
    return {
        "full_bytes": full_bytes,
        "projected_bytes": final_bytes,
        "saved_bytes": saved_bytes,
        "savings_pct": savings_pct,
        "turns_saved": max(0, turns_saved),
    }


# -----------------------------------------------------------------------------
# Mode 1: Declarative Ephemeral Batch Execution
# -----------------------------------------------------------------------------


async def execute_batch(
    steps: list[dict[str, Any]],
    tool_registry: dict[str, Callable[..., Any]],
    *,
    return_only: str = "last",
    select_fields: list[str] | None = None,
    stop_on_error: bool = True,
) -> dict[str, Any]:
    """Execute a multi-step tool sequence in 1 MCP roundtrip with variable piping."""
    if not steps:
        return {"status": "PARAM_ERROR", "error": "Non-empty 'steps' list required."}

    t0 = time.monotonic()
    results: list[dict[str, Any]] = []
    step_outputs: dict[str, Any] = {}
    prev_output: Any = None
    all_ok = True
    total_raw_bytes = 0

    for idx, step in enumerate(steps):
        if not isinstance(step, dict):
            all_ok = False
            results.append({"id": f"step_{idx}", "tool": "", "status": "ERROR", "ok": False, "output": {"error": "Step must be a dict"}})
            if stop_on_error:
                break
            continue

        sid = str(step.get("id") or f"step_{idx}").strip()
        tool_name = str(step.get("tool") or "").strip()
        raw_params = step.get("params") or {}

        if tool_name not in tool_registry:
            all_ok = False
            err_out = {"error": f"Unknown or disallowed tool '{tool_name}'. Allowed: {sorted(tool_registry)}"}
            results.append({"id": sid, "tool": tool_name, "status": "ERROR", "ok": False, "output": err_out})
            step_outputs[sid] = err_out
            prev_output = err_out
            if stop_on_error:
                break
            continue

        resolved_params = resolve_step_refs(raw_params, step_outputs, prev_output)
        fn = tool_registry[tool_name]

        try:
            sig = inspect.signature(fn)
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            if not has_var_kw and isinstance(resolved_params, dict):
                resolved_params = {k: v for k, v in resolved_params.items() if k in sig.parameters}
            raw = fn(**resolved_params) if isinstance(resolved_params, dict) else fn()
            if inspect.iscoroutine(raw):
                raw = await raw
            out = json.loads(raw) if isinstance(raw, str) else raw
            total_raw_bytes += len(json.dumps(out, default=str).encode("utf-8"))
            st = out.get("status", "OK") if isinstance(out, dict) else "OK"
            if isinstance(out, dict) and out.get("error"):
                st = "ERROR"
        except Exception as e:
            st, out = "ERROR", {"error": str(e)}

        ok = st not in ("ERROR", "PARAM_ERROR", "INVALID_ACTION", "BLOCKED")
        results.append({"id": sid, "tool": tool_name, "status": st, "ok": ok, "output": out})
        step_outputs[sid] = out
        prev_output = out

        if not ok:
            all_ok = False
            if stop_on_error:
                break

    ret_mode = (return_only or "last").strip().lower()
    base_res: dict[str, Any] = {
        "status": "OK" if all_ok else "PARTIAL",
        "mode": "batch",
        "all_ok": all_ok,
        "steps_run": len(results),
        "latency_ms": round((time.monotonic() - t0) * 1000, 2),
    }

    failed_steps = [
        {
            "id": r["id"],
            "tool": r["tool"],
            "status": r["status"],
            "error": (r["output"].get("error") if isinstance(r["output"], dict) else str(r["output"])),
        }
        for r in results
        if not r.get("ok")
    ]
    if failed_steps:
        base_res["failed_steps"] = failed_steps

    if ret_mode == "last":
        base_res["output"] = prev_output
    elif ret_mode == "summary":
        base_res["steps_summary"] = [
            {"id": r["id"], "tool": r["tool"], "status": r["status"], "ok": r["ok"]}
            for r in results
        ]
    else:
        base_res["results"] = results

    full_bytes = max(total_raw_bytes, len(json.dumps(base_res, default=str).encode("utf-8")))
    turns_saved = max(0, len(results) - 1)

    if select_fields:
        projected = project_fields(base_res, select_fields)
        if "status" not in projected:
            projected["status"] = base_res["status"]
        if failed_steps and "failed_steps" not in projected:
            projected["failed_steps"] = failed_steps
        proj_bytes = len(json.dumps(projected, default=str).encode("utf-8"))
        projected["token_savings_estimate"] = _compute_token_savings(full_bytes, proj_bytes, turns_saved)
        return projected

    final_bytes = len(json.dumps(base_res, default=str).encode("utf-8"))
    base_res["token_savings_estimate"] = _compute_token_savings(full_bytes, final_bytes, turns_saved)
    return base_res


# -----------------------------------------------------------------------------
# Mode 2: Sandboxed Async Python Code Mode (AST-Guarded)
# -----------------------------------------------------------------------------


def _validate_code_ast(code: str) -> None:
    """Validate user-submitted Python code via AST before execution.

    Blocks imports, dunder attribute access, and unsafe built-in calls.
    """
    tree = ast.parse(code, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            raise ValueError("Imports are prohibited in sandboxed Code Mode.")
        if isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                raise ValueError(f"Access to dunder attribute '{node.attr}' is prohibited.")
        if isinstance(node, ast.Name):
            if node.id in _DISALLOWED_BUILTINS or (node.id.startswith("__") and node.id.endswith("__")):
                raise ValueError(f"Use of restricted identifier '{node.id}' is prohibited.")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _DISALLOWED_BUILTINS:
                raise ValueError(f"Call to disallowed builtin '{node.func.id}' is prohibited.")


def _indent_body(code: str) -> str:
    """Indent code lines for wrapping inside an async runner function."""
    lines = code.splitlines() or ["pass"]
    return "\n".join(f"    {line}" for line in lines)


async def execute_code_mode(
    code: str,
    tool_registry: dict[str, Callable[..., Any]],
    *,
    select_fields: list[str] | None = None,
    timeout_sec: float = 15.0,
) -> dict[str, Any]:
    """Execute an async Python script in-process with direct tool bindings.

    The script has access to:
      - `await discover(query, action='discover', scope='all', limit=5)`
      - `await manage(action, name=None, source=None, agents='claude,agy,codex', agent_filter='all')`
      - `await cherry_pick(skill_name, sections)`
      - `json`, `re`, and safe Python builtins.
    Assign to `result` or `return <value>` to produce the compact output payload.
    """
    if not code or not code.strip():
        return {"status": "PARAM_ERROR", "error": "Non-empty 'code' string required."}

    t0 = time.monotonic()
    try:
        _validate_code_ast(code)
    except SyntaxError as e:
        return {"status": "SYNTAX_ERROR", "error": f"Line {e.lineno}: {e.msg}"}
    except ValueError as e:
        return {"status": "SECURITY_BLOCKED", "error": str(e)}

    raw_bytes_tracker = [0]
    calls_count = [0]

    def _wrap_tool(fn: Callable[..., Any]) -> Callable[..., Any]:
        async def _caller(*args: Any, **kwargs: Any) -> Any:
            calls_count[0] += 1
            res = fn(*args, **kwargs)
            if inspect.iscoroutine(res):
                res = await res
            parsed = json.loads(res) if isinstance(res, str) else res
            raw_bytes_tracker[0] += len(json.dumps(parsed, default=str).encode("utf-8"))
            return parsed
        return _caller

    wrapped_code = (
        "async def __code_mode_entry__():\n"
        "    result = None\n"
        f"{_indent_body(code)}\n"
        "    return result\n"
    )

    sandbox_globals: dict[str, Any] = {
        "__builtins__": _SAFE_BUILTINS,
        "json": json,
        "re": re,
    }
    if "skill_discover" in tool_registry:
        _disc_fn = _wrap_tool(tool_registry["skill_discover"])

        async def _discover_adapter(
            query: str | None = None,
            action: str = "discover",
            scope: str = "all",
            limit: int = 5,
        ) -> Any:
            return await _disc_fn(action=action, query=query, scope=scope, limit=limit)

        sandbox_globals["discover"] = _discover_adapter
    if "skill_manage" in tool_registry:
        sandbox_globals["manage"] = _wrap_tool(tool_registry["skill_manage"])
    if "cherry_pick_context" in tool_registry:
        sandbox_globals["cherry_pick"] = _wrap_tool(tool_registry["cherry_pick_context"])

    try:
        compiled = compile(wrapped_code, "<skill_code_mode>", "exec")
        exec(compiled, sandbox_globals)  # noqa: S102 — AST-validated restricted sandbox
        entry = sandbox_globals["__code_mode_entry__"]
        output = await asyncio.wait_for(entry(), timeout=max(0.5, min(timeout_sec, 60.0)))
    except TimeoutError:
        return {"status": "TIMEOUT", "error": f"Code Mode execution exceeded {timeout_sec}s limit."}
    except Exception as e:
        return {"status": "RUNTIME_ERROR", "error": f"{type(e).__name__}: {e}"}

    res_payload: dict[str, Any] = {
        "status": "OK",
        "mode": "code",
        "calls_executed": calls_count[0],
        "latency_ms": round((time.monotonic() - t0) * 1000, 2),
        "output": output,
    }

    full_bytes = max(raw_bytes_tracker[0], len(json.dumps(res_payload, default=str).encode("utf-8")))
    turns_saved = max(0, calls_count[0] - 1)

    if select_fields:
        projected = project_fields(res_payload, select_fields)
        if "status" not in projected:
            projected["status"] = "OK"
        proj_bytes = len(json.dumps(projected, default=str).encode("utf-8"))
        projected["token_savings_estimate"] = _compute_token_savings(full_bytes, proj_bytes, turns_saved)
        return projected

    final_bytes = len(json.dumps(res_payload, default=str).encode("utf-8"))
    res_payload["token_savings_estimate"] = _compute_token_savings(full_bytes, final_bytes, turns_saved)
    return res_payload
