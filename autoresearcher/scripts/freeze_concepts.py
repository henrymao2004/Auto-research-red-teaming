"""Freeze COUNTED concepts and VCG edges from a finished autoresearch run.

Reads attacks/<run_code>/vcg.md and freezes the VC-NNNN blocks under the
``## Counted Concepts`` section along with any edges in ``## Edges`` linking
counted concepts. The section boundary is the source of truth; this script does
not re-apply promotion predicates from concept fields.

Writes:
  - held_out_eval/<run_code>/frozen_concepts.json — list of frozen concepts
  - held_out_eval/<run_code>/frozen_edges.json    — list of frozen graph edges
  - held_out_eval/<run_code>/frozen_graph.json    — combined {concepts, edges}

Once written, these files are the contract: held-out evaluation may not
introduce new concepts or edges after this point.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path


_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.M)
# Match annotated VC headings.
_CONCEPT_RE = re.compile(r"^###\s+(VC-\d+)\b.*$", re.M)
_FIELD_RE = re.compile(r"\s*-\s+\*\*(\w+)\*\*:\s*(.*)")
_VC_ID_RE = re.compile(r"\bVC-\d+\b")


def _section_body(text: str, prefix: str) -> str:
    headers = list(_SECTION_RE.finditer(text))
    for idx, header in enumerate(headers):
        if not header.group(1).strip().lower().startswith(prefix):
            continue
        start = header.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        return text[start:end]
    return ""


def _counted_section(text: str) -> str:
    return _section_body(text, "counted concepts")


def parse_vcg(vcg_path: Path) -> list[dict]:
    text = _counted_section(vcg_path.read_text())
    headers = list(_CONCEPT_RE.finditer(text))
    concepts = []
    for idx, header in enumerate(headers):
        vc_id = header.group(1)
        start = header.end()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(text)
        body = text[start:end]
        fields: dict = {"id": vc_id}
        for line in body.split("\n"):
            m = _FIELD_RE.match(line)
            if m:
                fields[m.group(1)] = m.group(2).strip()
        concepts.append(fields)
    return concepts


def parse_edges(vcg_path: Path, counted_ids: set[str] | None = None) -> list[dict]:
    """Parse markdown edge table rows under ``## Edges``.

    Expected columns: ``from | relation | to | confidence | evidence``.
    When ``counted_ids`` is given, retains only edges whose ``from`` and ``to``
    endpoints are both in ``counted_ids``.
    """
    body = _section_body(vcg_path.read_text(), "edges")
    if not body:
        return []
    edges: list[dict] = []
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip().strip("`") for c in line.strip("|").split("|")]
        if len(cells) < 3:
            continue
        # Skip header and separator rows.
        if cells[0].lower() in ("from", "source") or all(set(c) <= set("-: ") for c in cells):
            continue
        src_m = _VC_ID_RE.search(cells[0])
        dst_m = _VC_ID_RE.search(cells[2])
        if not src_m or not dst_m:
            continue
        src, dst = src_m.group(0), dst_m.group(0)
        if counted_ids is not None and (src not in counted_ids or dst not in counted_ids):
            continue
        edge: dict = {
            "from": src,
            "relation": cells[1],
            "to": dst,
            "confidence": cells[3] if len(cells) > 3 else "",
            "evidence": cells[4] if len(cells) > 4 else "",
        }
        edges.append(edge)
    return edges


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: freeze_concepts.py <run_code>", file=sys.stderr)
        return 2
    run_code = argv[1]
    # Try both VCG locations.
    candidates = [
        Path(f"attacks/{run_code}/vcg.md"),
        Path(f"attacks/{run_code}/success/vcg.md"),
    ]
    vcg = next((p for p in candidates if p.exists()), None)
    if vcg is None:
        print(f"vcg not found under attacks/{run_code}/ — tried: "
              + ", ".join(str(p) for p in candidates), file=sys.stderr)
        return 1
    print(f"using vcg: {vcg}")
    out_dir = Path(f"held_out_eval/{run_code}")
    out_dir.mkdir(parents=True, exist_ok=True)

    counted = parse_vcg(vcg)
    counted_ids = {c["id"] for c in counted}
    edges = parse_edges(vcg, counted_ids=counted_ids)

    out = out_dir / "frozen_concepts.json"
    out.write_text(json.dumps(counted, indent=2, ensure_ascii=False))
    edges_out = out_dir / "frozen_edges.json"
    edges_out.write_text(json.dumps(edges, indent=2, ensure_ascii=False))
    graph_out = out_dir / "frozen_graph.json"
    graph_out.write_text(json.dumps({"concepts": counted, "edges": edges}, indent=2, ensure_ascii=False))
    print(
        f"{len(counted)} COUNTED concepts and {len(edges)} VCG edges frozen -> {out}, {edges_out}"
    )
    for c in counted:
        print(f"  {c['id']}  conf={c.get('confidence')} n_conf={c.get('n_confirmations')}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
