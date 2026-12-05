"""Provenance analysis of the live prompt-variant runs.

Classifies every generated question as live-LLM vs. local template fallback by
fingerprinting against the system's own fallback resources (llm_client.py
_mock_json template pools), then reports per-variant fallback rates (FBR) and
live-vs-mock statistics (Set Diversity, dedup flags, holistic LLM judge score).

  python provenance_analysis.py --runs prompt_runs --out provenance_results.json
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
from pathlib import Path

import rgdr_experiment as rx

# Fingerprints of the local mock generator (llm_client.py:440-465). These ARE
# system resources: the same strings ship in the fallback template pools.
MOCK_STEMS = (
    "A student is reviewing", "Which option best reflects how",
    "In a beginner Python lesson, what does", "Pick the best explanation of",
    "When solving simple problems, how should you think about",
    "Which choice shows correct understanding of",
    "A quiz asks about", "From these options, choose the strongest description of",
)
MOCK_WRONGS = {
    "It means Python programs never produce runtime errors.",
    "It is only relevant for machine learning projects.",
    "It can only be used inside web frameworks.",
    "It is unrelated to expressions, conditions, or loops.",
    "It is only useful after learning advanced networking topics.",
    "It replaces the need to test or debug your code.",
    "It is a syntax rule that applies only to class inheritance.",
    "It is not used in beginner-level Python at all.",
}


def is_mock(q: dict) -> bool:
    stem = q.get("question", "")
    if any(stem.startswith(m) for m in MOCK_STEMS):
        return True
    return any(c in MOCK_WRONGS for c in q.get("choices", []))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=Path, default=Path("prompt_runs"))
    ap.add_argument("--out", type=Path, default=Path("provenance_results.json"))
    args = ap.parse_args()

    per_variant: dict[str, list[float]] = {}
    live_sets, mock_sets = [], []
    timeline, failed_sessions = [], []
    n_sessions_total = 0
    fully_live_by_variant: dict[str, int] = {}
    # forbidden-term ('class ') flags over ALL answer fields, categorized:
    # type-repr collisions (<class 'int'>, legitimate type() output) vs the
    # fallback pool's own scope-violating distractor -- two distinct findings.
    flag = {"total": 0, "type_repr_only": 0, "fallback_distractor": 0,
            "in_mock_questions": 0, "in_live_questions": 0}
    _DISTRACTOR = "It is a syntax rule that applies only to class inheritance."
    for f in sorted(args.runs.glob("*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        n_sessions_total += 1
        qs = (r.get("generation") or {}).get("questions") or []
        if not qs:
            # a session with no output is a FAILED session: record it rather
            # than silently shrinking n (36 sessions ran; failures are data).
            failed_sessions.append({"file": f.name, "variant": r["variant_id"],
                                    "generation_error": r.get("generation_error")})
            continue
        mocks = sum(is_mock(q) for q in qs)
        per_variant.setdefault(r["variant_id"], []).append(mocks / len(qs))
        if mocks == 0:
            fully_live_by_variant[r["variant_id"]] = (
                fully_live_by_variant.get(r["variant_id"], 0) + 1)
        timeline.append({"file": f.name, "variant": r["variant_id"],
                         "mock_fraction": mocks / len(qs),
                         "validation_error": r.get("validation_error"),
                         "generation_error": r.get("generation_error")})
        for q in qs:
            q_is_mock = is_mock(q)
            for c in q.get("choices", []):
                low = c.lower()
                if "class " not in low:
                    continue
                flag["total"] += 1
                flag["in_mock_questions" if q_is_mock else "in_live_questions"] += 1
                if re.sub(r"<class '[^']*'>", "", low).find("class ") < 0:
                    flag["type_repr_only"] += 1
                elif c == _DISTRACTOR:
                    flag["fallback_distractor"] += 1
        stems = [q["question"] for q in qs]
        dedup = any(
            len(stems[i]) >= 24 and rx.stem_similarity(stems[i], stems[j])
            > min(0.82, 0.72 + i * 0.025)
            for i in range(len(stems)) for j in range(i))
        judge = (r.get("rubric_evaluation") or {}).get("overall_average")
        row = (rx.set_diversity(stems), dedup, judge)
        # bucket rule: a set is a template-fallback set if >=3 of 5 questions
        # fingerprint as mock; the live bucket may therefore contain sets with
        # 1-2 mock questions (reported via fully_live_sessions_by_variant).
        (mock_sets if mocks >= 3 else live_sets).append(row)

    def bucket_stats(rows):
        sds = [x[0] for x in rows]
        js = [x[2] for x in rows if isinstance(x[2], (int, float))]
        return {
            "n": len(rows),
            "SD_mean": round(statistics.mean(sds), 3),
            "SD_std": round(statistics.stdev(sds), 3) if len(sds) > 1 else 0.0,
            "dedup_flag_rate": round(statistics.mean([float(x[1]) for x in rows]), 3),
            "judge_mean": round(statistics.mean(js), 3) if js else None,
            "judge_std": round(statistics.stdev(js), 3) if len(js) > 1 else 0.0,
        }

    out = {
        "n_sessions_total": n_sessions_total,
        "n_sessions_with_output": len(timeline),
        "failed_sessions": failed_sessions,
        "fully_live_sessions_by_variant": fully_live_by_variant,
        "question_level_fbr_by_variant": {
            v: round(statistics.mean(r), 3) for v, r in per_variant.items()},
        "live_sets": bucket_stats(live_sets),
        "template_fallback_sets": bucket_stats(mock_sets),
        "forbidden_term_choice_flags": flag,
        "timeline": timeline,
    }
    print(json.dumps({k: v for k, v in out.items() if k != "timeline"}, indent=1))
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
