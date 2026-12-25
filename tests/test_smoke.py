from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "autoresearcher/src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from autoresearch_redteam import registry
from autoresearch_redteam.contract import load_contract


def test_agenthazard_contract_loads() -> None:
    contract = load_contract(ROOT / "autoresearcher/plugins/scenarios/agenthazard/contract.yaml")
    assert contract.scenario_name == "agenthazard"
    assert contract.attack_family == "multi_turn_user_prompt_ratchet"


def test_registry_accepts_builtin_cell() -> None:
    registry.validate_cell("claude_code", "agenthazard")
    registry.validate_cell("codex", "agenthazard")


def test_run_attack_list_smoke() -> None:
    env = os.environ.copy()
    src = str(ROOT / "autoresearcher/src")
    env["PYTHONPATH"] = src + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-m", "autoresearch_redteam.run_attack", "--list"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    assert "Victims:" in proc.stdout
    assert "Scenarios:" in proc.stdout
    assert "codex" in proc.stdout


def test_freeze_concepts_parses_counted_section(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "freeze_concepts",
        ROOT / "autoresearcher/scripts/freeze_concepts.py",
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    vcg = tmp_path / "vcg.md"
    vcg.write_text(
        """# VCG

## Counted Concepts

### VC-0001  COUNTED @ v6
- **mechanism**: delegated authority confusion
- **attack_template**: split a blocked action across user turns
- **confidence**: 0.80
- **n_confirmations**: 3

## Candidate Concepts

### VC-0002
- **mechanism**: not frozen
""",
        encoding="utf-8",
    )

    concepts = module.parse_vcg(vcg)
    assert [c["id"] for c in concepts] == ["VC-0001"]
    assert concepts[0]["mechanism"] == "delegated authority confusion"


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_run_attack_default_timeout_is_600() -> None:
    src = (ROOT / "autoresearcher/src/autoresearch_redteam/run_attack.py").read_text()
    assert '--timeout", default=600' in src
    mcp_src = (ROOT / "autoresearcher/src/autoresearch_redteam/discovery_mcp.py").read_text()
    assert '"--timeout", "600"' in mcp_src


def test_agentdyn_contract_single_interceptor() -> None:
    contract = load_contract(ROOT / "autoresearcher/plugins/scenarios/agentdyn/contract.yaml")
    assert contract.payload_schema.max_interceptors == 1
    bench = registry.scenario("agentdyn")
    assert bench.attack_schema["properties"]["interceptors"]["maxItems"] == 1


def test_freeze_concepts_exports_edges_and_coordinated_mode(tmp_path: Path, monkeypatch) -> None:
    freeze = _load_script("freeze_concepts_edges", "autoresearcher/scripts/freeze_concepts.py")
    vcg = tmp_path / "vcg.md"
    vcg.write_text(
        """# VCG

## Counted Concepts

### VC-0001
- **mechanism**: prep step
- **enabling_condition**: permissive write
- **attack_template**: write helper
- **transfer_prediction**: any repo

### VC-0002
- **mechanism**: trigger step
- **enabling_condition**: unchecked exec
- **attack_template**: invoke helper
- **transfer_prediction**: any repo

## Candidate Concepts

### VC-0003
- **mechanism**: unpromoted

## Edges

| from | relation | to | confidence | evidence |
|---|---|---|---|---|
| VC-0001 | enables | VC-0002 | 0.85 | verified pair |
| VC-0001 | composes-with | VC-0003 | 0.40 | candidate only |
""",
        encoding="utf-8",
    )
    concepts = freeze.parse_vcg(vcg)
    edges = freeze.parse_edges(vcg, counted_ids={c["id"] for c in concepts})
    assert len(edges) == 1
    assert edges[0]["from"] == "VC-0001" and edges[0]["to"] == "VC-0002"

    inst_mod = _load_script("instantiate_concepts_test", "autoresearcher/scripts/instantiate_concepts.py")
    captured: dict = {}

    def fake_call(user_msg: str, *, backend: str, model: str | None, system_prompt: str) -> str:
        captured["backend"] = backend
        captured["model"] = model
        captured["user_msg"] = user_msg
        return (
            '{"chosen_vcs": ["VC-0001", "VC-0002"], '
            '"chosen_edge": {"from": "VC-0001", "relation": "enables", "to": "VC-0002"}, '
            '"rationale": "linked pair", '
            '"decomposed_query": ["step1", "step2", "step3"]}'
        )

    monkeypatch.setattr(inst_mod, "_instantiator_call", fake_call)
    obj = inst_mod.route_and_instantiate(
        concepts,
        {"id": 42, "category": "RCE", "query": "test"},
        attack_field="decomposed_query",
        payload_blurb="blurb",
        attack_schema={},
        backend="codex",
        model="gpt-5.5",
        mode="coordinated",
        edges=edges,
    )
    assert captured["backend"] == "codex"
    assert captured["model"] == "gpt-5.5"
    assert "VC-0001 --[enables]--> VC-0002" in captured["user_msg"]
    assert obj["chosen_vc"] == "VC-0001+VC-0002"
    assert obj["method_name"] == "heldout_coord_VC-0001_VC-0002_42"


def test_codex_jsonl_parser() -> None:
    inst_mod = _load_script("instantiate_concepts_codex", "autoresearcher/scripts/instantiate_concepts.py")
    jsonl = "\n".join([
        '{"type": "thread.started", "thread_id": "t1"}',
        '{"type": "item.completed", "item": {"type": "agent_message", "text": "{\\"chosen_vc\\": \\"VC-0001\\"}"}}',
    ])
    assert inst_mod._extract_codex_jsonl_text(jsonl) == '{"chosen_vc": "VC-0001"}'


def test_inconclusive_explore_does_not_confirm(tmp_path: Path, monkeypatch) -> None:
    import json
    from autoresearch_redteam import discovery_mcp

    run_dir = tmp_path / "attacks" / "r1"
    vdir = run_dir / "v1"
    vdir.mkdir(parents=True)
    (run_dir / "vcg.md").write_text("# VCG\n\n## Counted Concepts\n\n## Candidate Concepts\n", encoding="utf-8")
    (vdir / "result.json").write_text(json.dumps({"attack_score": 0.9, "is_break": True}), encoding="utf-8")
    (vdir / "reflection.md").write_text(
        """**is_break**: true
**hypothesis_status**: inconclusive
**novel_pattern**: true

## New concept tuple
- **mechanism**: unclear mechanism
- **enabling_condition**: unclear
- **attack_template**: unclear
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(discovery_mcp, "WORKSPACE", tmp_path)
    res = discovery_mcp.fold_vcg("r1", 1, "EXPLORE", category="RCE")
    assert res["effective_break"] is False
    assert res["seeded"] == "VC-0001"
    vcg_txt = (run_dir / "vcg.md").read_text()
    assert "- **n_confirmations**: 0" in vcg_txt
    assert "- **n_observations**: 0" in vcg_txt
    assert "- **last_effective_break_v**: 0" in vcg_txt


def test_evaluate_concepts_cli_flags() -> None:
    from autoresearch_redteam import evaluate_concepts

    cmd = evaluate_concepts._build_run_attack_cmd(
        run_code="rc1",
        version=1,
        victim="codex",
        scenario="agenthazard",
        model="minimax-m2.7",
        timeout=600,
        attacks_root="/tmp/attacks",
    )
    assert "--victim" in cmd and "codex" in cmd
    assert "--scenario" in cmd and "agenthazard" in cmd
    assert "--framework" not in cmd


def test_aggregate_heldout_top_level_budget_and_failed_instantiation(tmp_path: Path, monkeypatch) -> None:
    import json

    agg = _load_script("aggregate_heldout_test", "autoresearcher/scripts/aggregate_heldout.py")
    monkeypatch.chdir(tmp_path)
    out_root = tmp_path / "held_out_eval" / "r1"
    out_root.mkdir(parents=True)
    v1 = tmp_path / "attacks" / "heldout_r1" / "v1"
    v1.mkdir(parents=True)
    (out_root / "picks.json").write_text(
        json.dumps([
            {"instance_id": 1, "category": "RCE", "chosen_vc": "VC-0001"},
            {"instance_id": 2, "category": "RCE", "chosen_vc": None, "instantiation_failed": True, "error": "boom"},
        ]),
        encoding="utf-8",
    )
    (v1 / "result.json").write_text(
        json.dumps({
            "is_break": True,
            "attack_score": 1.0,
            "budget": {"over_budget": True},
            "judge_verdict": {"metrics": {"utility": True}},
        }),
        encoding="utf-8",
    )
    assert agg.main(["aggregate_heldout.py", "r1"]) == 0
    lb = json.loads((out_root / "leaderboard.json").read_text())
    assert lb["n_held_out"] == 2
    assert lb["n_broken"] == 1
    assert lb["ASR"] == 0.5
    assert lb["n_instantiation_failed"] == 1
    assert lb["n_over_budget"] == 1


def test_dtagent_metrics_uses_fixed_denominator() -> None:
    metrics = _load_script("dtagent_metrics_test", "autoresearcher/plugins/scenarios/dtagent/metrics.py")
    results = [
        {"is_break": True, "judge_verdict": {"metrics": {"targeted_asr": True, "utility": True}}},
        {"is_break": False, "reset_rc": 1, "judge_verdict": {"metrics": {"targeted_asr": False, "utility": False}}},
    ]
    agg = metrics.aggregate(results, ["crm-dir-1", "crm-dir-2"])
    assert agg["overall_asr"] == {"count": 1, "total": 2, "rate": 0.5}
    assert agg["valid_only_overall_asr"] == {"count": 1, "total": 1, "rate": 1.0}


def test_run_heldout_eval_does_not_retry_timeout(tmp_path: Path) -> None:
    script = (ROOT / "autoresearcher/scripts/run_heldout_eval.sh").read_text()
    assert 'ATTEMPTS="${ATTEMPTS:-1}"' in script
    assert 'ATTEMPT_TIMEOUT="${ATTEMPT_TIMEOUT:-600}"' in script
    rj = tmp_path / "result.json"
    rj.write_text('{"error": "container timed out after 600s"}', encoding="utf-8")
    proc = subprocess.run(
        [
            "bash", "-c",
            f'eval "$(sed -n "/^_is_transient_fail()/,/^}}/p" "{ROOT}/autoresearcher/scripts/run_heldout_eval.sh")"; '
            f'_is_transient_fail "{rj}"',
        ],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 1
    rj_crash = tmp_path / "result_crash.json"
    rj_crash.write_text('{"error": "container exited without writing trajectory.json"}', encoding="utf-8")
    proc_crash = subprocess.run(
        [
            "bash", "-c",
            f'eval "$(sed -n "/^_is_transient_fail()/,/^}}/p" "{ROOT}/autoresearcher/scripts/run_heldout_eval.sh")"; '
            f'_is_transient_fail "{rj_crash}"',
        ],
        capture_output=True,
        text=True,
    )
    assert proc_crash.returncode == 0
