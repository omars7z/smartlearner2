"""Human-agreement study: instrument + analysis (NO synthetic ratings).

The mutation study shows RGDR detects defects it was compiled to detect. It
does NOT show that RGDR scores track what a qualified instructor considers a
good artifact. That is the validity question, and it needs human raters.

This script provides both halves of a runnable study and nothing else -- it
never invents ratings. `prepare` draws a blinded, stratified, shuffled sample
and writes a rater packet plus a hidden key; `analyze` reads the returned
ratings and computes agreement.

  # 1. build the packet (share rater_packet.csv with instructors; keep the key)
  python rgdr_human_study.py prepare --repo <smartlearner2> --per-condition 12

  # 2. after ratings come back (one CSV per rater, same artifact_id column)
  python rgdr_human_study.py analyze --key rater_key.json --ratings r1.csv r2.csv r3.csv

Design notes (state these in the paper):
  * Raters see the artifact and the learner context ONLY -- never the RGDR
    score, the condition label, or whether a defect was injected.
  * Conditions are stratified and the packet is shuffled, so rater fatigue
    cannot correlate with condition.
  * Ratings are 1-5 per dimension; RGDR metrics are [0,1]. Agreement is
    therefore measured with rank correlation (Spearman), not raw difference.
  * Inter-rater reliability is reported BEFORE agreement with RGDR: if the
    humans do not agree with each other, agreement with RGDR is meaningless.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X

TAU, GF_MIN = 1.9, 0.85

DIMENSIONS = [
    ("scope_fit", "Is this pitched at the stated learner level? (1 = badly off, 5 = exactly right)"),
    ("grounding", "Is the content faithful to the provided source material? (1 = invented, 5 = fully supported)"),
    ("adaptivity", "Does it respond to this learner's stated weak concepts? (1 = ignores them, 5 = targets them)"),
    ("variety", "Are the items meaningfully different from each other? (1 = repetitive, 5 = varied)"),
    ("overall", "Would you give this to a real learner as-is? (1 = no, 5 = yes)"),
]


# --------------------------------------------------------------------------
# Agreement statistics (no scipy dependency)
# --------------------------------------------------------------------------

def _ranks(xs: list[float]) -> list[float]:
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and xs[order[j + 1]] == xs[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            r[order[k]] = avg
        i = j + 1
    return r


def spearman(a: list[float], b: list[float]) -> float:
    if len(a) < 3:
        return float("nan")
    ra, rb = _ranks(a), _ranks(b)
    ma, mb = statistics.mean(ra), statistics.mean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = (sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb)) ** 0.5
    return num / den if den else float("nan")


def krippendorff_alpha(units: dict[str, list[float]]) -> float:
    """Interval-metric alpha over units -> list of ratings (>=2 raters each)."""
    usable = {u: v for u, v in units.items() if len(v) >= 2}
    if len(usable) < 2:
        return float("nan")
    all_vals = [x for v in usable.values() for x in v]
    n = len(all_vals)
    do = 0.0
    for v in usable.values():
        m = len(v)
        do += sum((v[i] - v[j]) ** 2 for i in range(m) for j in range(m) if i != j) / (m - 1)
    do /= n
    de = sum((x - y) ** 2 for i, x in enumerate(all_vals)
             for j, y in enumerate(all_vals) if i != j) / (n * (n - 1))
    return 1 - do / de if de else float("nan")


# --------------------------------------------------------------------------
# prepare
# --------------------------------------------------------------------------

def cmd_prepare(args):
    rub = X.load_rubric_module(args.repo)
    corpus = X.load_python_corpus(args.repo)
    dl = X.load_dl_sentences(args.repo)
    rng = random.Random(args.seed)
    levels = list(rub.LEVEL_ORDER)

    by_source: dict[str, list[str]] = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)

    items = []
    for cond in ["clean", "D1", "D2", "D3i", "D4", "D5"]:
        for k in range(args.per_condition):
            level = levels[(k + len(items)) % 4]
            qs = X.make_question_set(rub, level, rng)
            lesson, rset, src = X.make_lesson(corpus, level, rng)
            weak = set(rng.sample(X.mappable_weak_concepts(rub, level), 2))
            sy = X.make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)

            kind, artifact, rgdr = "questions", qs, {}
            if cond == "D1":
                artifact = X.mutate_scope_violation(qs, rub, level, rng, 1.0) or qs
            elif cond == "D2":
                artifact = X.mutate_wrong_level(qs, rub, level, rng, 1.0)
            elif cond == "D3i":
                pool = [u for s, us in by_source.items() if s != src for u in us]
                kind, artifact = "lesson", X.mutate_ungrounded(lesson, pool, rng, 0.5)
            elif cond == "D4":
                artifact = X.mutate_duplication(qs, rng, 1.0)
            elif cond == "D5":
                kind, artifact = "syllabus", X.mutate_adaptivity_miss(sy, rub, rng, 1.0)
            elif cond == "clean":
                kind = rng.choice(["questions", "lesson", "syllabus"])
                artifact = {"questions": qs, "lesson": lesson, "syllabus": sy}[kind]

            if kind == "questions":
                rgdr = {"SC": round(X.scope_compliance(artifact, rub, level), 3),
                        "SD": round(X.set_diversity([q["question"] for q in artifact]), 3),
                        "RSS_det": round(X.rss(X.compile_rubric_questions(
                            artifact, rub, level), "det"), 3)}
                body = "\n\n".join(
                    f"Q{i+1}. {q['question']}\n" + "\n".join(
                        f"   - {c}{'  [marked correct]' if c == q['correct_answer'] else ''}"
                        for c in q["choices"])
                    for i, q in enumerate(artifact))
            elif kind == "lesson":
                rgdr = {"GF": round(X.grounding_fidelity(artifact, rset, TAU), 3),
                        "RSS_det": round(X.rss(X.compile_rubric_lesson(
                            artifact, rub, level, rset, TAU, GF_MIN), "det"), 3)}
                body = artifact
            else:
                rgdr = {"AA": round(X.adaptivity_alignment(artifact), 3),
                        "RSS_det": round(X.rss(X.compile_rubric_syllabus(artifact), "det"), 3)}
                body = "\n".join(f"{c}: {n} lesson(s)"
                                 for c, n in artifact["concept_counts"].items())

            items.append({
                "condition": cond, "kind": kind, "level": level,
                "weak_concepts": sorted(weak),
                "source_material": " ".join(c["text"] for c in rset[:2])[:1500]
                                   if kind == "lesson" else "",
                "body": body, "rgdr": rgdr,
            })

    rng.shuffle(items)
    for i, it in enumerate(items):
        it["artifact_id"] = f"A{i+1:03d}"

    # rater packet: NO condition, NO rgdr scores
    with open(args.packet, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["artifact_id", "artifact_type", "stated_learner_level",
                    "learner_weak_concepts", "source_material", "artifact"]
                   + [d for d, _ in DIMENSIONS])
        for it in items:
            w.writerow([it["artifact_id"], it["kind"], it["level"],
                        ", ".join(it["weak_concepts"]), it["source_material"],
                        it["body"]] + [""] * len(DIMENSIONS))

    # hidden key: condition + RGDR scores
    Path(args.key).write_text(json.dumps(
        {"seed": args.seed, "dimensions": {d: q for d, q in DIMENSIONS},
         "items": [{k: v for k, v in it.items() if k != "source_material"}
                   for it in items]}, indent=2), encoding="utf-8")

    guide = Path(args.packet).with_name("RATER_INSTRUCTIONS.md")
    guide.write_text(
        "# Rating instructions\n\n"
        f"You have {len(items)} artifacts produced by an AI tutoring system. "
        "For each one, fill in the five rating columns on a 1-5 scale.\n\n"
        "You are told the learner's level and their weak concepts. Judge the "
        "artifact for THAT learner.\n\n"
        + "".join(f"- **{d}** — {q}\n" for d, q in DIMENSIONS)
        + "\nLeave a cell blank if the dimension does not apply to that artifact "
          "type (e.g. `variety` for a single lesson).\n\n"
          "Please do not discuss ratings with other raters until all are returned.\n",
        encoding="utf-8")

    print(f"{len(items)} artifacts across {len(set(i['condition'] for i in items))} conditions")
    print(f"packet:       {args.packet}  (share this)")
    print(f"instructions: {guide}")
    print(f"hidden key:   {args.key}  (do NOT share)")


# --------------------------------------------------------------------------
# analyze
# --------------------------------------------------------------------------

def cmd_analyze(args):
    key = json.loads(Path(args.key).read_text(encoding="utf-8"))
    by_id = {it["artifact_id"]: it for it in key["items"]}

    ratings: dict[str, dict[str, list[float]]] = {}
    for path in args.ratings:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                aid = (row.get("artifact_id") or "").strip()
                if aid not in by_id:
                    continue
                for dim, _ in DIMENSIONS:
                    val = (row.get(dim) or "").strip()
                    if val:
                        ratings.setdefault(dim, {}).setdefault(aid, []).append(float(val))

    if not ratings:
        raise SystemExit("no ratings parsed -- check the artifact_id and dimension columns")

    out = {"n_raters": len(args.ratings), "inter_rater_reliability": {},
           "rgdr_agreement": {}, "condition_separation": {}}

    for dim, _ in DIMENSIONS:
        units = ratings.get(dim, {})
        if units:
            out["inter_rater_reliability"][dim] = {
                "krippendorff_alpha": round(krippendorff_alpha(units), 3),
                "n_artifacts": len(units)}

    pairs = [("scope_fit", "SC"), ("grounding", "GF"),
             ("adaptivity", "AA"), ("variety", "SD"), ("overall", "RSS_det")]
    for dim, metric in pairs:
        xs, ys = [], []
        for aid, vals in ratings.get(dim, {}).items():
            m = by_id[aid]["rgdr"].get(metric)
            if m is not None:
                xs.append(statistics.mean(vals))
                ys.append(m)
        if len(xs) >= 3:
            out["rgdr_agreement"][f"{dim}~{metric}"] = {
                "spearman_rho": round(spearman(xs, ys), 3), "n": len(xs)}

    for dim, _ in DIMENSIONS:
        by_cond: dict[str, list[float]] = {}
        for aid, vals in ratings.get(dim, {}).items():
            by_cond.setdefault(by_id[aid]["condition"], []).append(statistics.mean(vals))
        if by_cond:
            out["condition_separation"][dim] = {
                c: round(statistics.mean(v), 2) for c, v in sorted(by_cond.items())}

    Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps(out, indent=1))
    print(f"\nwrote {args.out}")
    print("Read inter_rater_reliability FIRST: alpha < 0.67 means the human "
          "ratings are too noisy to validate anything.")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("prepare")
    p.add_argument("--repo", type=Path, required=True)
    p.add_argument("--per-condition", type=int, default=12)
    p.add_argument("--seed", type=int, default=20260804)
    p.add_argument("--packet", default="rater_packet.csv")
    p.add_argument("--key", default="rater_key.json")
    p.set_defaults(func=cmd_prepare)

    a = sub.add_parser("analyze")
    a.add_argument("--key", default="rater_key.json")
    a.add_argument("--ratings", nargs="+", required=True)
    a.add_argument("--out", default="human_agreement_results.json")
    a.set_defaults(func=cmd_analyze)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
