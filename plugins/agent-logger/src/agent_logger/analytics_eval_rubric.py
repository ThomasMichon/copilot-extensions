"""Stage-1 low-cost per-session rubric extractor (``agent-logger.session-rubric`` v1).

Evaluates bounded Stage-0 packets independently (in parallel, with bounded
retries and strict JSON schema validation) and caches every validated result
by ``(session_id, packet_sha256, rubric_version, judge_model)`` so reruns
never re-spend LLM tokens.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from agent_logger.analytics_eval_cohort import compute_packet_sha256

SESSION_RUBRIC_SCHEMA = "agent-logger.session-rubric"
SESSION_RUBRIC_VERSION = 1

TASK_CLASSES = frozenset({
    "bugfix",
    "feature",
    "refactor",
    "investigation",
    "ops_infra",
    "docs_planning",
    "review",
    "other",
})
OUTCOMES = frozenset({
    "achieved",
    "partial",
    "abandoned",
    "blocked_valid",
    "blocked_false",
    "unclear",
})
EFFICIENCY_VERDICTS = frozenset({"efficient", "acceptable", "wasteful"})
STUCK_LOOP_TYPES = frozenset({
    "none",
    "tool_loop",
    "reasoning_circle",
    "context_thrash",
    "premature_giveup",
})
REFUSAL_TYPES = frozenset({
    "none",
    "safety_filter",
    "invented_policy_blocker",
    "unnecessary_ask_user",
    "passive_pause",
})
TOOL_ROOT_CAUSES = frozenset({
    "quoting",
    "path_error",
    "arg_contract",
    "flaky_env",
    "missing_discovery",
    "permission",
    "other",
})
PROMPT_GAP_TAGS = frozenset({
    "missing_acceptance_criteria",
    "missing_context",
    "unstated_constraint",
    "scope_ambiguity",
    "late_correction",
    "other",
})

DEFAULT_STAGE1_COMMAND: tuple[str, ...] = (
    "copilot",
    "-p",
    "Follow the instructions and evaluate the context provided on stdin. "
    "Return ONLY a single valid JSON object.",
    "--model",
    "{model}",
    "--silent",
)

EvaluatorFn = Callable[[str, dict[str, Any]], str]


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def parse_runner_command(raw_cmd: str | None) -> list[str]:
    """Parse an optional ``--runner-cmd`` string into an argv template."""
    if not raw_cmd or not raw_cmd.strip():
        return list(DEFAULT_STAGE1_COMMAND)
    tokens = shlex.split(raw_cmd, posix=(os.name != "nt"))
    if os.name == "nt":
        tokens = [t[1:-1] if len(t) >= 2 and t[0] == t[-1] == '"' else t for t in tokens]
    if not tokens:
        raise ValueError("runner command cannot be empty")
    return tokens


def invoke_headless_command(
    command_template: list[str],
    *,
    model: str,
    prompt: str,
    timeout_s: float = 180.0,
) -> str:
    """Invoke a configured headless CLI runner with *prompt* via placeholder or stdin."""
    uses_prompt_arg = any("{prompt}" in tok for tok in command_template)
    uses_prompt_file = any("{prompt_file}" in tok for tok in command_template)
    prompt_file_path: Path | None = None
    try:
        if uses_prompt_file:
            fd, tmp_name = tempfile.mkstemp(prefix="agent-logger-eval-prompt-", suffix=".txt")
            prompt_file_path = Path(tmp_name)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(prompt)
        argv: list[str] = []
        for tok in command_template:
            resolved = tok.replace("{model}", model)
            if uses_prompt_arg:
                resolved = resolved.replace("{prompt}", prompt)
            if uses_prompt_file and prompt_file_path is not None:
                resolved = resolved.replace("{prompt_file}", str(prompt_file_path))
            argv.append(resolved)
        stdin_payload = None if (uses_prompt_arg or uses_prompt_file) else prompt
        proc = subprocess.run(
            argv,
            input=stdin_payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **no_window_kwargs(),
        )
    finally:
        if prompt_file_path is not None:
            prompt_file_path.unlink(missing_ok=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(f"runner exited with code {proc.returncode}: {err}")
    return str(proc.stdout)


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """Extract the first valid top-level JSON object from model output."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("empty model response")
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    decoder = json.JSONDecoder()
    pos = 0
    while True:
        start = text.find("{", pos)
        if start < 0:
            break
        try:
            obj, _end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        if isinstance(obj, dict):
            return obj
        pos = start + 1
    raise ValueError("no valid JSON object found in model response")


def _check_enum(raw: dict[str, Any], key: str, allowed: frozenset[str]) -> str:
    val = raw.get(key)
    if not isinstance(val, str) or val.strip() not in allowed:
        raise ValueError(
            f"field {key!r} must be one of {sorted(allowed)}, got {val!r}"
        )
    return val.strip()


def _check_turn_list(raw_val: Any, *, field_name: str) -> list[int]:
    if raw_val is None:
        return []
    if not isinstance(raw_val, list):
        raise ValueError(f"field {field_name!r} must be a list of turn numbers")
    out: list[int] = []
    for item in raw_val[:50]:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError(f"field {field_name!r} contains invalid turn number {item!r}")
        out.append(item)
    return sorted(set(out))


def _check_short_str(raw_val: Any, *, field_name: str, max_len: int = 300) -> str:
    if raw_val is None:
        return ""
    if not isinstance(raw_val, str):
        raise ValueError(f"field {field_name!r} must be a string")
    return raw_val.strip()[:max_len]


def validate_rubric_result(
    raw: Any,
    *,
    session_id: str,
    packet_sha256: str,
    judge_model: str,
    machine: str | None = None,
) -> dict[str, Any]:
    """Validate and canonicalize a Stage-1 ``agent-logger.session-rubric`` v1 object."""
    if not isinstance(raw, dict):
        raise ValueError("rubric payload must be a JSON object")

    task_class = _check_enum(raw, "task_class", TASK_CLASSES)
    comp = raw.get("complexity")
    if isinstance(comp, bool) or not isinstance(comp, int) or not (1 <= comp <= 5):
        raise ValueError(f"field 'complexity' must be an integer 1..5, got {comp!r}")
    outcome = _check_enum(raw, "outcome", OUTCOMES)
    efficiency = _check_enum(raw, "efficiency_verdict", EFFICIENCY_VERDICTS)
    primary_waste_driver = _check_short_str(
        raw.get("primary_waste_driver"), field_name="primary_waste_driver", max_len=200
    )

    stuck_raw = raw.get("stuck_loop")
    if isinstance(stuck_raw, str):
        stuck_type = stuck_raw.strip()
        stuck_turns: list[int] = []
        stuck_note = ""
    elif isinstance(stuck_raw, dict):
        stuck_type = _check_enum(stuck_raw, "type", STUCK_LOOP_TYPES)
        stuck_turns = _check_turn_list(
            stuck_raw.get("turns"), field_name="stuck_loop.turns"
        )
        stuck_note = _check_short_str(
            stuck_raw.get("note"), field_name="stuck_loop.note", max_len=240
        )
    else:
        raise ValueError("field 'stuck_loop' must be a string or {type, turns, note} object")
    if stuck_type not in STUCK_LOOP_TYPES:
        raise ValueError(f"invalid stuck_loop type {stuck_type!r}")

    refusal_raw = raw.get("refusal_or_overcaution")
    if isinstance(refusal_raw, str):
        refusal_type = refusal_raw.strip()
        refusal_turns: list[int] = []
        refusal_note = ""
    elif isinstance(refusal_raw, dict):
        refusal_type = _check_enum(refusal_raw, "type", REFUSAL_TYPES)
        refusal_turns = _check_turn_list(
            refusal_raw.get("turns"), field_name="refusal_or_overcaution.turns"
        )
        refusal_note = _check_short_str(
            refusal_raw.get("note"), field_name="refusal_or_overcaution.note", max_len=240
        )
    else:
        raise ValueError(
            "field 'refusal_or_overcaution' must be a string or {type, turns, note} object"
        )
    if refusal_type not in REFUSAL_TYPES:
        raise ValueError(f"invalid refusal_or_overcaution type {refusal_type!r}")

    pitfalls_raw = raw.get("model_pitfalls")
    if pitfalls_raw is None:
        pitfalls_raw = []
    if not isinstance(pitfalls_raw, list):
        raise ValueError("field 'model_pitfalls' must be a list")
    pitfalls: list[dict[str, Any]] = []
    for item in pitfalls_raw[:20]:
        if isinstance(item, str) and item.strip():
            pitfalls.append({"tag": item.strip()[:80], "note": "", "turns": []})
        elif isinstance(item, dict):
            tag = _check_short_str(item.get("tag"), field_name="model_pitfalls[].tag", max_len=80)
            if not tag:
                raise ValueError("model_pitfalls entry missing non-empty 'tag'")
            pitfalls.append({
                "tag": tag,
                "note": _check_short_str(
                    item.get("note"), field_name="model_pitfalls[].note", max_len=240
                ),
                "turns": _check_turn_list(item.get("turns"), field_name="model_pitfalls[].turns"),
            })
        else:
            raise ValueError("model_pitfalls entries must be strings or objects")

    tools_raw = raw.get("tool_struggle_root_causes")
    if tools_raw is None:
        tools_raw = []
    if not isinstance(tools_raw, list):
        raise ValueError("field 'tool_struggle_root_causes' must be a list")
    tool_causes: list[dict[str, Any]] = []
    for item in tools_raw[:20]:
        if not isinstance(item, dict):
            raise ValueError("tool_struggle_root_causes entries must be objects")
        tool_name = _check_short_str(
            item.get("tool"), field_name="tool_struggle_root_causes[].tool", max_len=80
        )
        if not tool_name:
            raise ValueError("tool_struggle_root_causes entry missing 'tool'")
        cause = _check_enum(item, "root_cause", TOOL_ROOT_CAUSES)
        tool_causes.append({
            "tool": tool_name,
            "root_cause": cause,
            "note": _check_short_str(
                item.get("note"), field_name="tool_struggle_root_causes[].note", max_len=240
            ),
        })

    gaps_raw = raw.get("operator_prompt_gaps")
    if gaps_raw is None:
        gaps_raw = []
    if not isinstance(gaps_raw, list):
        raise ValueError("field 'operator_prompt_gaps' must be a list")
    prompt_gaps: list[dict[str, Any]] = []
    for item in gaps_raw[:20]:
        if not isinstance(item, dict):
            raise ValueError("operator_prompt_gaps entries must be objects")
        tag = _check_enum(item, "tag", PROMPT_GAP_TAGS)
        prompt_gaps.append({
            "tag": tag,
            "suggestion": _check_short_str(
                item.get("suggestion"),
                field_name="operator_prompt_gaps[].suggestion",
                max_len=280,
            ),
        })

    loose_raw = raw.get("dangling_loose_ends")
    if loose_raw is None:
        loose_raw = []
    if not isinstance(loose_raw, list):
        raise ValueError("field 'dangling_loose_ends' must be a list")
    loose_ends: list[str] = []
    for item in loose_raw[:20]:
        if not isinstance(item, str):
            raise ValueError("dangling_loose_ends entries must be strings")
        cleaned = item.strip()[:240]
        if cleaned:
            loose_ends.append(cleaned)

    res: dict[str, Any] = {
        "schema": SESSION_RUBRIC_SCHEMA,
        "version": SESSION_RUBRIC_VERSION,
        "session_id": session_id,
        "packet_sha256": packet_sha256,
        "judge_model": judge_model,
        "task_class": task_class,
        "complexity": comp,
        "outcome": outcome,
        "efficiency_verdict": efficiency,
        "primary_waste_driver": primary_waste_driver,
        "stuck_loop": {
            "type": stuck_type,
            "turns": stuck_turns,
            "note": stuck_note,
        },
        "refusal_or_overcaution": {
            "type": refusal_type,
            "turns": refusal_turns,
            "note": refusal_note,
        },
        "model_pitfalls": pitfalls,
        "tool_struggle_root_causes": tool_causes,
        "operator_prompt_gaps": prompt_gaps,
        "dangling_loose_ends": loose_ends,
    }
    if machine:
        res["machine"] = machine
    return res


def stage1_cache_key(
    session_id: str,
    packet_sha256: str,
    judge_model: str,
    *,
    rubric_version: int = SESSION_RUBRIC_VERSION,
) -> str:
    """Compute a deterministic cache key for one Stage-1 rubric evaluation."""
    raw = f"{session_id}|{packet_sha256}|v{rubric_version}|{judge_model}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_stage1_prompt(packet: dict[str, Any], *, feedback: str | None = None) -> str:
    """Build the Stage-1 per-session evaluation prompt for a low-cost judge model."""
    meta = {
        "session_id": packet.get("session_id"),
        "primary_model": packet.get("primary_model"),
        "time_bucket": packet.get("time_bucket"),
        "cohort_role": packet.get("cohort_role"),
        "anomaly_flags": packet.get("anomaly_flags") or [],
        "analytics_summary": packet.get("analytics_summary") or {},
        "digest_analytics_summary": packet.get("digest_analytics_summary") or {},
        "outcome": packet.get("outcome") or {},
    }
    schema_hint = {
        "task_class": sorted(TASK_CLASSES),
        "complexity": "integer 1 (trivial) to 5 (multi-subsystem / high ambiguity)",
        "outcome": sorted(OUTCOMES),
        "efficiency_verdict": sorted(EFFICIENCY_VERDICTS),
        "primary_waste_driver": "short phrase or empty string if efficient",
        "stuck_loop": {
            "type": sorted(STUCK_LOOP_TYPES),
            "turns": "[int]",
            "note": "short evidence",
        },
        "refusal_or_overcaution": {
            "type": sorted(REFUSAL_TYPES),
            "turns": "[int]",
            "note": "short evidence",
        },
        "model_pitfalls": [{"tag": "snake_case_tag", "note": "short evidence", "turns": "[int]"}],
        "tool_struggle_root_causes": [
            {"tool": "tool_name", "root_cause": sorted(TOOL_ROOT_CAUSES), "note": "short evidence"}
        ],
        "operator_prompt_gaps": [
            {"tag": sorted(PROMPT_GAP_TAGS), "suggestion": "concise rewrite suggestion"}
        ],
        "dangling_loose_ends": ["short description of unverified/skipped work or uncleaned state"],
    }
    parts = [
        "You are an objective agentic-session evaluator.",
        "Analyze the structured telemetry and redacted transcript digest below.",
        "Return ONLY a single valid JSON object matching this exact schema (no prose, no fences):",
        json.dumps(schema_hint, indent=2),
        "",
        "## Session Telemetry & Outcome",
        json.dumps(meta, indent=2, sort_keys=True),
        "",
        "## Redacted Analysis Digest",
        str(packet.get("transcript_markdown") or ""),
    ]
    if feedback:
        parts.extend([
            "",
            "## Validation Feedback From Previous Attempt",
            f"Your previous response failed schema validation: {feedback}",
            "Return ONLY a single valid JSON object correcting this error.",
        ])
    return "\n".join(parts) + "\n"


def _load_packets(packets_dir: Path) -> list[dict[str, Any]]:
    root = packets_dir.expanduser().resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"packets directory not found: {root}")
    manifest_path = root / "packets-manifest.json"
    packet_paths: list[Path] = []
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in manifest.get("packets") or []:
            rel = entry.get("packet_file")
            if not isinstance(rel, str) or not rel.strip():
                raise ValueError(f"invalid packet_file entry in {manifest_path}: {entry!r}")
            candidate = root / rel
            if not candidate.is_file():
                raise FileNotFoundError(
                    f"manifest-listed packet file not found: {candidate}"
                )
            packet_paths.append(candidate)
    else:
        sub = root / "packets"
        scan_dir = sub if sub.is_dir() else root
        packet_paths = sorted(
            p for p in scan_dir.glob("*.json") if p.name != "packets-manifest.json"
        )

    packets: list[dict[str, Any]] = []
    for ppath in packet_paths:
        doc = json.loads(ppath.read_text(encoding="utf-8"))
        if isinstance(doc, dict) and doc.get("session_id"):
            # Always recompute semantic hash on load so edited packets invalidate cache.
            doc["packet_sha256"] = compute_packet_sha256(doc)
            packets.append(doc)
    return packets


def run_stage1_eval(
    packets_dir: Path,
    *,
    out_dir: Path,
    judge_model: str,
    command_template: list[str] | None = None,
    evaluator: EvaluatorFn | None = None,
    max_workers: int = 4,
    max_retries: int = 2,
    timeout_s: float = 180.0,
    dry_run: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Run cached Stage-1 rubric extraction over all packets in *packets_dir*."""
    if not judge_model.strip():
        raise ValueError("judge_model must be non-empty")
    if max_workers < 1:
        raise ValueError("max_workers must be >= 1")
    if max_retries < 0:
        raise ValueError("max_retries must be >= 0")

    packets = _load_packets(packets_dir)
    out_root = out_dir.expanduser().resolve()
    stage1_dir = out_root / "stage1"
    cache_dir = stage1_dir / "cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    cmd = list(command_template) if command_template is not None else list(DEFAULT_STAGE1_COMMAND)

    cached_results: list[dict[str, Any]] = []
    pending: list[tuple[dict[str, Any], Path]] = []

    for packet in packets:
        sid = str(packet["session_id"])
        mach = str(packet.get("machine") or "").strip() or None
        psha = str(packet["packet_sha256"])
        ckey = stage1_cache_key(sid, psha, judge_model)
        cpath = cache_dir / f"{ckey}.json"
        if not force and cpath.is_file():
            try:
                cached_raw = json.loads(cpath.read_text(encoding="utf-8"))
                validated = validate_rubric_result(
                    cached_raw,
                    session_id=sid,
                    packet_sha256=psha,
                    judge_model=judge_model,
                    machine=mach,
                )
                cached_results.append(validated)
                continue
            except (OSError, json.JSONDecodeError, ValueError):
                pass
        pending.append((packet, cpath))

    if dry_run:
        plan = {
            "schema": "agent-logger.stage1-run",
            "version": SESSION_RUBRIC_VERSION,
            "dry_run": True,
            "judge_model": judge_model,
            "runner_command": [tok.replace("{model}", judge_model) for tok in cmd],
            "total_packets": len(packets),
            "cache_hits": len(cached_results),
            "pending_evaluations": len(pending),
            "evaluated": 0,
            "failed": 0,
            "results": sorted(cached_results, key=lambda r: r["session_id"]),
            "errors": [],
        }
        _atomic_write_json(stage1_dir / "dry-run-plan.json", plan)
        return plan

    def _eval_one(
        packet: dict[str, Any], cpath: Path
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        sid = str(packet["session_id"])
        mach = str(packet.get("machine") or "").strip() or None
        psha = str(packet["packet_sha256"])
        last_err = ""
        for _attempt in range(max_retries + 1):
            prompt = build_stage1_prompt(packet, feedback=last_err or None)
            try:
                if evaluator is not None:
                    raw_out = evaluator(prompt, packet)
                else:
                    raw_out = invoke_headless_command(
                        cmd, model=judge_model, prompt=prompt, timeout_s=timeout_s
                    )
                parsed = extract_json_object(raw_out)
                validated = validate_rubric_result(
                    parsed,
                    session_id=sid,
                    packet_sha256=psha,
                    judge_model=judge_model,
                    machine=mach,
                )
                _atomic_write_json(cpath, validated)
                return validated, None
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
        return None, {"session_id": sid, "machine": mach, "error": last_err}

    new_results: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    if pending:
        workers = min(max_workers, len(pending))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_eval_one, pkt, cp) for pkt, cp in pending]
            for fut in as_completed(futs):
                res, err = fut.result()
                if res is not None:
                    new_results.append(res)
                if err is not None:
                    errors.append(err)

    all_results = sorted(
        cached_results + new_results,
        key=lambda r: (
            str(r.get("session_id") or ""),
            str(r.get("machine") or ""),
            str(r.get("packet_sha256") or ""),
        ),
    )
    errors.sort(
        key=lambda e: (str(e.get("session_id") or ""), str(e.get("machine") or ""))
    )

    summary = {
        "schema": "agent-logger.stage1-run",
        "version": SESSION_RUBRIC_VERSION,
        "dry_run": False,
        "judge_model": judge_model,
        "total_packets": len(packets),
        "cache_hits": len(cached_results),
        "evaluated": len(new_results),
        "failed": len(errors),
        "results": all_results,
        "errors": errors,
    }
    _atomic_write_json(stage1_dir / "results.json", summary)
    return summary
