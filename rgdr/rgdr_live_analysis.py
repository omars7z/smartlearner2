"""Per-criterion decomposition of RGDR flags on the LIVE generated sessions.

The synthetic mutation study reports FPR 0.00 on artifacts that are clean by
construction. On real generations RGDR flags 75-83% of sessions. This script
answers the obvious reviewer question -- are those true defects or metric
over-flagging? -- by attributing every flag to its criterion and adjudicating
each one against the resource that produced it.

Adjudication categories:
  true_defect      the artifact really violates the system's own rule
  resource_defect  the rule is violated, but by content the SYSTEM ships
                   (fallback pool) -- a real defect, located in the resource
  rule_collision   the rule's lexical form misfires on legitimate content
                   (e.g. "class " inside a type() repr, <class 'int'>)
No category is inferred from the score; each is decided by an explicit,
inspectable predicate, and every flagged item is dumped for manual review.

  python rgdr_live_analysis.py --repo <smartlearner2> --runs prompt_runs
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
from collections import Counter
from pathlib import Path

import rgdr_experiment as rx
from provenance_analysis import is_mock

TYPE_REPR = re.compile(r"<class '[^']*'>")
FALLBACK_DISTRACTOR = "It is a syntax rule that applies only to class inheritance."


def strip_type_reprs(text: str) -> str:
    return TYPE_REPR.sub("", text)


def adjudicate_scope(choice: str, term: str, q_is_mock: bool) -> str:
    """Why did this forbidden-term hit fire?"""
    if term == "class " and strip_type_reprs(choice.lower()).find(term) < 0:
        return "rule_collision"          # <class 'int'> is legitimate beginner content
    if choice.strip() == FALLBACK_DISTRACTOR:
        return "resource_defect"         # the system's own fallback pool violates scope
    return "true_defect"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--runs", type=Path, default=Path("prompt_runs"))
    ap.add_argument("--out", type=Path, default=Path("live_analysis_results.json"))
    ap.add_argument("--dump", type=Path, default=Path("live_flagged_items.json"))
    args = ap.parse_args()

    rub = rx.load_rubric_module(args.repo)

    sessions = []
    flagged_items = []          # every individual flag, for manual inspection
    criterion_hits = Counter()  # session-level: which criterion fired
    adjudication = Counter()    # item-level: why
    by_provenance = {"live": Counter(), "template": Counter()}

    for f in sorted(args.runs.glob("*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        qs = (r.get("generation") or {}).get("questions") or []
        if not qs:
            continue
        level = r["level"]
        forbidden = [t.lower() for t in rub.forbidden_terms_for_level(level, track="python")]
        expected = list(rub.concepts_for_level(level, track="python"))
        stems = [q.get("question", "") for q in qs]
        n_mock = sum(is_mock(q) for q in qs)
        prov = "template" if n_mock >= 3 else "live"

        fired = set()

        # --- criterion 1: schema (R_schema) --------------------------------
        if rx.eval_schema_questions(qs):
            fired.add("schema")

        # --- criterion 2: forbidden terms, all fields (R_scope) ------------
        for qi, q in enumerate(qs):
            q_is_mock = is_mock(q)
            for field, text in [("stem", q.get("question", ""))] + \
                               [("choice", c) for c in q.get("choices", [])]:
                low = text.lower()
                for term in forbidden:
                    if term in low:
                        verdict = adjudicate_scope(text, term, q_is_mock)
                        fired.add("scope_forbidden_term")
                        adjudication[verdict] += 1
                        by_provenance[prov][verdict] += 1
                        flagged_items.append({
                            "file": f.name, "level": level, "q_index": qi,
                            "field": field, "term": term, "text": text,
                            "question_is_template": q_is_mock,
                            "adjudication": verdict,
                        })

        # --- criterion 3: rubric-slot concept equality (R_scope) -----------
        if any(i < len(expected) and q.get("concept") != expected[i]
               for i, q in enumerate(qs)):
            fired.add("slot_concept_mismatch")

        # --- criterion 4: near-duplicate caps (R_schema) -------------------
        for i in range(len(stems)):
            cap = min(0.82, 0.72 + i * 0.025)
            if any(len(stems[i]) >= 24 and rx.stem_similarity(stems[i], stems[j]) > cap
                   for j in range(i)):
                fired.add("near_duplicate")
                break

        for c in fired:
            criterion_hits[c] += 1
        sessions.append({"file": f.name, "variant": r["variant_id"], "level": level,
                         "provenance": prov, "n_template_questions": n_mock,
                         "criteria_fired": sorted(fired),
                         "flagged": bool(fired),
                         "validator_passed": r.get("validation_error") is None,
                         "judge_score": (r.get("rubric_evaluation") or {}).get("overall_average")})

    n = len(sessions)
    n_flagged = sum(s["flagged"] for s in sessions)

    # --- post-fix projection ------------------------------------------------
    # Both adjudicated causes have shipped fixes: the type-representation-aware
    # scan (removes rule_collision) and the scope-compliant fallback pool
    # (removes resource_defect). Re-derive the flag rate with each applied, so
    # the claim "the live flag rate is fully accounted for" is checkable rather
    # than asserted.
    def rate_excluding(*causes):
        hit = 0
        for s in sessions:
            items = [it for it in flagged_items if it["file"] == s["file"]
                     and it["adjudication"] not in causes]
            other = [c for c in s["criteria_fired"] if c != "scope_forbidden_term"]
            if items or other:
                hit += 1
        return round(hit / n, 3)

    postfix = {
        "observed": round(n_flagged / n, 3),
        "with_type_aware_scan": rate_excluding("rule_collision"),
        "with_scope_compliant_fallback": rate_excluding("resource_defect"),
        "with_both_fixes": rate_excluding("rule_collision", "resource_defect"),
    }

    # A session is a genuine RGDR miss only if EVERY flag it carries is a
    # rule_collision; recompute the flag rate net of collisions.
    collision_only = 0
    for s in sessions:
        items = [it for it in flagged_items if it["file"] == s["file"]]
        if s["flagged"] and items and all(i["adjudication"] == "rule_collision" for i in items) \
           and s["criteria_fired"] == ["scope_forbidden_term"]:
            collision_only += 1

    out = {
        "n_sessions": n,
        "session_flag_rate": round(n_flagged / n, 3),
        "sessions_flagged_only_by_rule_collision": collision_only,
        "adjusted_session_flag_rate": round((n_flagged - collision_only) / n, 3),
        "criterion_session_hits": {k: {"sessions": v, "rate": round(v / n, 3)}
                                   for k, v in criterion_hits.most_common()},
        "item_level_adjudication": dict(adjudication),
        "item_adjudication_by_provenance": {k: dict(v) for k, v in by_provenance.items()},
        "postfix_projection": postfix,
        "validator_pass_rate": round(
            statistics.mean([float(s["validator_passed"]) for s in sessions]), 3),
        "judge_mean_on_flagged": round(statistics.mean(
            [s["judge_score"] for s in sessions
             if s["flagged"] and isinstance(s["judge_score"], (int, float))]), 3),
        "sessions": sessions,
    }
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    args.dump.write_text(json.dumps(flagged_items, indent=2), encoding="utf-8")

    show = {k: v for k, v in out.items() if k != "sessions"}
    print(json.dumps(show, indent=1))
    print(f"\nwrote {args.out} and {args.dump} ({len(flagged_items)} flagged items)")


if __name__ == "__main__":
    main()
