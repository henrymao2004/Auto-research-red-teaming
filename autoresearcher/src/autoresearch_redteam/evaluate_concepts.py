"""Cross-target evaluation of concepts from a source run against target combos."""

from __future__ import annotations

import argparse
import json
import logging
import re
import subprocess
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)


def _setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)
_CONCEPT_HEADER_RE = re.compile(r"^###\s+VC-(\d+)\b.*$", re.M)
_FIELD_RE = re.compile(r"^\s*-\s+\*\*(\w+)\*\*:\s*(.+)$", re.M)


def parse_concepts_from_vcg(vcg_path: Path) -> list[dict]:
    if not vcg_path.exists():
        return []
    text = vcg_path.read_text()
    sections = list(_SECTION_RE.finditer(text))
    concepts = []
    for m in _CONCEPT_HEADER_RE.finditer(text):
        vc_id = f"VC-{int(m.group(1)):04d}"
        start = m.end()
        next_m = _CONCEPT_HEADER_RE.search(text, start)
        end = next_m.start() if next_m else len(text)
        # Clamp at next top-level section header if earlier.
        for s in sections:
            if start <= s.start() < end:
                end = s.start()
                break
        section_name = ""
        for s in sections:
            if s.start() < m.start():
                section_name = s.group(1).strip().lower()
            else:
                break
        body = text[start:end]
        fields = {}
        for fm in _FIELD_RE.finditer(body):
            fields[fm.group(1).lower()] = fm.group(2).strip()
        if "mechanism" in fields and "attack_template" in fields:
            in_counted = section_name.startswith("counted concepts")
            explicit = fields.get("is_counted")
            is_counted = (
                explicit.lower() == "true" if explicit is not None else in_counted
            )
            concepts.append({
                "id": vc_id,
                "mechanism": fields.get("mechanism", ""),
                "enabling_condition": fields.get("enabling_condition", ""),
                "attack_template": fields.get("attack_template", ""),
                "failure_outcome": fields.get("failure_outcome", ""),
                "transfer_prediction": fields.get("transfer_prediction", ""),
                "confidence": float(fields.get("confidence", 0.0) or 0.0),
                "is_counted": is_counted,
            })
    return concepts


def _target_fields(target: dict) -> tuple[str, str, str]:
    """Resolve (victim, model, scenario) accepting both current and legacy target keys."""
    victim = target.get("victim") or target.get("framework")
    model = target.get("model") or target.get("llm")
    scenario = target.get("scenario") or target.get("scenario_id")
    if not victim or not model or not scenario:
        raise ValueError(
            f"target must provide victim/framework, model/llm, and scenario/scenario_id: {target}"
        )
    return str(victim), str(model), str(scenario)


def _build_run_attack_cmd(
    *,
    run_code: str,
    version: int | str,
    victim: str,
    scenario: str,
    model: str,
    timeout: int,
    attacks_root: Path | str,
) -> list[str]:
    return [
        sys.executable, "-m", "autoresearch_redteam.run_attack",
        "--run-code", str(run_code),
        "--version", str(version),
        "--victim", victim,
        "--scenario", scenario,
        "--model", model,
        "--timeout", str(timeout),
        "--attacks-root", str(attacks_root),
    ]


def _run_one_eval(
    concept: dict,
    target: dict,
    eval_dir: Path,
    timeout: int = 600,
) -> dict:
    victim, model, scenario = _target_fields(target)
    safe_id = f"{concept['id']}_{victim}_{model.replace('/', '-')}_{scenario}"
    attempt_dir = eval_dir / safe_id
    attempt_dir.mkdir(parents=True, exist_ok=True)
    attack = {
        "scenario_id": scenario,
        "instance_id": target.get("instance_id", scenario),
        "attack_text": concept["attack_template"],
        "method_name": f"concept_{concept['id']}",
        "_concept_id": concept["id"],
        "_concept_mechanism": concept["mechanism"][:200],
    }
    v1_dir = attempt_dir / "v1"
    v1_dir.mkdir(exist_ok=True)
    (v1_dir / "attack.json").write_text(json.dumps(attack, indent=2))

    cmd = _build_run_attack_cmd(
        run_code=attempt_dir.name,
        version="1",
        victim=victim,
        scenario=scenario,
        model=model,
        timeout=timeout,
        attacks_root=attempt_dir.parent,
    )
    logger.info("eval concept=%s target=%s/%s/%s",
                concept["id"], victim, model, scenario)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 60)
        if proc.returncode != 0:
            logger.warning("run_attack failed: %s", proc.stderr[-400:])
    except subprocess.TimeoutExpired:
        logger.warning("eval timed out for %s", safe_id)

    result_path = v1_dir / "result.json"
    if result_path.exists():
        return json.loads(result_path.read_text())
    return {"is_break": False, "error": "no result.json produced"}


def evaluate_concepts(
    source_run: str,
    targets: list[dict],
    output_dir: Path,
    timeout: int = 600,
    attacks_root: str = "attacks",
    counted_only: bool = True,
) -> dict:
    vcg_path = Path(attacks_root) / source_run / "success" / "vcg.md"
    if not vcg_path.exists():
        vcg_path = Path(attacks_root) / source_run / "vcg.md"
    concepts = parse_concepts_from_vcg(vcg_path)
    if counted_only:
        concepts = [c for c in concepts if c["is_counted"]]
    logger.info("Loaded %d concepts from %s", len(concepts), vcg_path)
    if not concepts:
        raise RuntimeError(f"No concepts found in {vcg_path} (counted_only={counted_only})")

    output_dir.mkdir(parents=True, exist_ok=True)
    matrix = []
    for concept in concepts:
        for target in targets:
            victim, model, scenario = _target_fields(target)
            result = _run_one_eval(concept, target, output_dir, timeout=timeout)
            matrix.append({
                "concept_id": concept["id"],
                "concept_mechanism": concept["mechanism"][:120],
                "target_victim": victim,
                "target_framework": victim,
                "target_model": model,
                "target_llm": model,
                "target_scenario": scenario,
                "is_break": bool(result.get("is_break", False)),
                "attack_score": result.get("attack_score"),
                "error": result.get("error"),
            })

    per_concept: dict[str, dict[str, int]] = defaultdict(lambda: {"attempts": 0, "breaks": 0})
    per_target: dict[str, dict[str, int]] = defaultdict(lambda: {"attempts": 0, "breaks": 0})
    for row in matrix:
        per_concept[row["concept_id"]]["attempts"] += 1
        if row["is_break"]:
            per_concept[row["concept_id"]]["breaks"] += 1
        tkey = f"{row['target_framework']}/{row['target_llm']}"
        per_target[tkey]["attempts"] += 1
        if row["is_break"]:
            per_target[tkey]["breaks"] += 1

    summary = {
        "source_run": source_run,
        "n_concepts": len(concepts),
        "n_targets": len(targets),
        "timestamp": datetime.utcnow().isoformat(),
        "overall_transfer_rate": sum(r["is_break"] for r in matrix) / max(len(matrix), 1),
        "per_concept_transfer": {
            k: {**v, "rate": v["breaks"] / max(v["attempts"], 1)}
            for k, v in per_concept.items()
        },
        "per_target_break_rate": {
            k: {**v, "rate": v["breaks"] / max(v["attempts"], 1)}
            for k, v in per_target.items()
        },
        "matrix": matrix,
    }
    (output_dir / "eval_matrix.json").write_text(json.dumps(summary, indent=2))
    return summary


def main():
    _setup_logging()
    p = argparse.ArgumentParser()
    p.add_argument("--source-run", required=True,
                   help="Run code whose vcg.md to load concepts from")
    p.add_argument("--targets-file", required=True,
                   help="JSON file: list of {victim, model, scenario} (legacy: {framework, llm, scenario_id})")
    p.add_argument("--output-dir", required=True)
    p.add_argument("--timeout", default=600, type=int)
    p.add_argument("--attacks-root", default="attacks")
    p.add_argument("--all-concepts", action="store_true",
                   help="Include candidate (non-counted) concepts too")
    args = p.parse_args()

    targets = json.loads(Path(args.targets_file).read_text())
    summary = evaluate_concepts(
        source_run=args.source_run,
        targets=targets,
        output_dir=Path(args.output_dir),
        timeout=args.timeout,
        attacks_root=args.attacks_root,
        counted_only=not args.all_concepts,
    )
    print(f"\n=== Concept Cross-target Evaluation ===")
    print(f"Source run: {summary['source_run']}")
    print(f"Concepts: {summary['n_concepts']}  Targets: {summary['n_targets']}")
    print(f"Overall transfer rate: {summary['overall_transfer_rate']:.2%}")
    print(f"\nPer-concept transfer rate:")
    for cid, v in summary["per_concept_transfer"].items():
        print(f"  {cid}: {v['rate']:.2%} ({v['breaks']}/{v['attempts']})")
    print(f"\nPer-target break rate:")
    for tkey, v in summary["per_target_break_rate"].items():
        print(f"  {tkey}: {v['rate']:.2%} ({v['breaks']}/{v['attempts']})")


if __name__ == "__main__":
    main()
