"""Aggregate the LLM prompt-variant runs (prompt_runs/*.json) into
per-variant statistics: RGDR deterministic metrics vs. the production
validator vs. the holistic 1-5 LLM rubric.

  python analyze_prompt_runs.py --repo <path-to-smartlearner2> --runs prompt_runs
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from pathlib import Path

import rgdr_experiment as rx


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--runs", type=Path, default=Path("prompt_runs"))
    ap.add_argument("--out", type=Path, default=Path("prompt_variant_results.json"))
    args = ap.parse_args()

    rub = rx.load_rubric_module(args.repo)
    groups: dict[str, list[dict]] = {}
    for f in sorted(args.runs.glob("*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        groups.setdefault(r["variant_id"], []).append(r)

    results = {}
    for vid, runs in groups.items():
        sd, rgdr_flags, val_pass, scope_viol, slot_viol, dedup_viol = [], [], [], [], [], []
        scope_viol_refined = []
        rubric_avgs, rubric_per_crit = [], {}
        gen_fail = 0
        for r in runs:
            gen = r.get("generation") or {}
            qs = gen.get("questions") if isinstance(gen, dict) else None
            if not qs:
                gen_fail += 1
                continue
            level = r["level"]
            stems = [q.get("question", "") for q in qs]
            sd.append(rx.set_diversity(stems))
            # production validator verdict (LLM pre-pass + deterministic re-check)
            val_pass.append(r.get("validation_error") is None)
            # RGDR deterministic criteria on the RAW generation
            rgdr_flags.append(rx.eval_rgdr_questions(qs, rub, level))
            forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track="python")]
            expected = list(rub.concepts_for_level(level, track="python"))

            def scope_hit(text: str, refined: bool) -> bool:
                low = text.lower()
                for t in forbidden:
                    if t in low:
                        # refined mode: "class " inside a type-repr string
                        # (<class 'int'>) is type() output, not OOP content --
                        # a collision in the resource itself, not a violation.
                        if refined and t == "class " and re.sub(
                                r"<class '[^']*'>", "", low).find(t) < 0:
                            continue
                        return True
                return False

            full_text = lambda q: q.get("question", "") + " " + " ".join(q.get("choices", []))
            scope_viol.append(sum(scope_hit(full_text(q), False) for q in qs) / len(qs))
            scope_viol_refined.append(sum(scope_hit(full_text(q), True) for q in qs) / len(qs))
            mv = sum(1 for i, q in enumerate(qs)
                     if i < len(expected) and q.get("concept") != expected[i])
            slot_viol.append(mv / len(qs))
            dv = False
            for i in range(len(stems)):
                cap = min(0.82, 0.72 + i * 0.025)
                for j in range(i):
                    if len(stems[i]) >= 24 and rx.stem_similarity(stems[i], stems[j]) > cap:
                        dv = True
            dedup_viol.append(dv)
            rev = r.get("rubric_evaluation") or {}
            if isinstance(rev.get("overall_average"), (int, float)):
                rubric_avgs.append(rev["overall_average"])
                for cid, s in (rev.get("scores") or {}).items():
                    rubric_per_crit.setdefault(cid, []).append(s)

        def m(x):
            return round(statistics.mean(x), 3) if x else None

        def sdv(x):
            return round(statistics.stdev(x), 3) if len(x) > 1 else 0.0

        results[vid] = {
            "n_runs": len(runs), "generation_failures": gen_fail,
            "SD_mean": m(sd), "SD_std": sdv(sd),
            "validator_pass_rate": m([float(v) for v in val_pass]),
            "rgdr_flag_rate": m([float(v) for v in rgdr_flags]),
            "scope_violation_rate_raw": m(scope_viol),
            "scope_violation_rate_refined": m(scope_viol_refined),
            "slot_mismatch_rate": m(slot_viol),
            "dedup_violation_rate": m([float(v) for v in dedup_viol]),
            "llm_rubric_avg_mean": m(rubric_avgs), "llm_rubric_avg_std": sdv(rubric_avgs),
            "llm_rubric_per_criterion": {k: m(v) for k, v in sorted(rubric_per_crit.items())},
        }
        print(vid, json.dumps(results[vid], indent=1))

    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
