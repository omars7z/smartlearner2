"""Feasibility-conditioned Adaptivity Alignment (AA_f): removing AA's
resource-caused false positives without losing detection power.

Section VI-F (sec:aagap) prices an honest weakness of AA (eq. 3). AA is the
fraction of the learner's weak concepts whose syllabus allocation exceeds the
level baseline. The core study draws weak concepts from `mappable_weak_concepts`
-- those the tier's syllabus map can actually expand. Production placement can
nominate ANY of its five rubric slots, and the cross-resource mapping gap of
Section VI-I(ii) (1/5 intermediate, 2/5 advanced, 3/5 top tier) means some
nominated concepts have no allocation key in the same tier's syllabus map. No
syllabus can lift their coverage above baseline, so AA charges the artifact for
a defect that lives between two resources: under the all-slots draw mean clean
AA falls 1.000 -> 0.680 and the syllabus FPR rises 0.00 -> 0.50
(aa_sampling_results.json).

The fix implemented here follows one design principle: an artifact-level metric
must measure the artifact, and a resource defect must surface as its own signal
with its own evidence link rather than as a silently degraded artifact score.

    W          = the learner's weak-concept set (R_state)
    W_feas     = { w in W : the instance's OWN allocation map (R_scope,
                   sy["baseline_counts"]) carries a key matching w }
    AA_f       = |{ w in W_feas : allocation(w) > baseline(w) }| / |W_feas|
    UWC        = W \\ W_feas, the unservable weak concepts, reported as a
                 separate resource-defect signal with an evidence link naming
                 both resource elements whose join failed.

Note that W_feas is computed per instance from the artifact's own baseline
allocation map with the SAME matching predicate `make_syllabus` uses to place
the +2 expansions, so feasibility is a property of the instance, not of a
global lookup table.

EDGE CASE (documented convention). When W_feas is empty -- every nominated weak
concept is unservable -- AA_f is 0/0 and therefore UNDEFINED. Such an instance
is reported as undefined and excluded from every AA_f mean, FPR and AUROC; it
is never imputed as 0.0 (which would re-introduce exactly the false positive
this metric removes) and never as 1.0 (which would launder a resource defect
into a passing artifact score). The adaptivity criterion abstains at the
artifact level and the whole weak set is counted in UWC instead. Per-tier
counts of these instances are reported below.

Everything is measured under the production-realistic draw (weak concepts from
all five placement slots), with N and seed matching the other scripts, so the
unconditioned AA columns reproduce aa_sampling_results.json. Deterministic and
offline: no LLM calls, results.json and every other artifact untouched.

  python rgdr_aa_feasible.py --repo <smartlearner2> --out aa_feasible_results.json
"""

from __future__ import annotations

import argparse
import json
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X

AA_MIN = 0.75

# Section VI-I(ii)'s reported mapping gap, the claim item 4 checks against.
PAPER_MAPPING_GAP = {"beginner": 0, "intermediate": 1, "advanced": 2,
                     "very_advanced": 3}

LABEL = {"beginner": "beginner", "intermediate": "intermediate",
         "advanced": "advanced", "very_advanced": "top"}


# ---------------------------------------------------------------------------
# AA_f, UWC, and the artifact-level verdict that can abstain
# ---------------------------------------------------------------------------

def concept_matches(concept: str, w: str) -> bool:
    """The predicate `make_syllabus` and `adaptivity_alignment` both use to
    join a placement concept (R_state) to a syllabus allocation key (R_scope).
    Reproduced verbatim so feasibility and expansion cannot disagree."""
    return (w.split(" (")[0].lower() in concept.lower()
            or concept.split(" (")[0].lower() in w.lower())


def feasible_weak(sy) -> list[str]:
    """W_feas: weak concepts this instance's own allocation map CAN expand."""
    keys = list(sy["baseline_counts"])
    return [w for w in sy["weak_concepts"]
            if any(concept_matches(c, w) for c in keys)]


def unservable_weak(sy) -> list[str]:
    """UWC: weak concepts no allocation of this syllabus could ever serve."""
    feas = set(feasible_weak(sy))
    return [w for w in sy["weak_concepts"] if w not in feas]


def aa_feasible(sy):
    """AA_f in [0,1], or None when W_feas is empty (undefined, see docstring)."""
    feas = feasible_weak(sy)
    if not feas:
        return None
    counts, base = sy["concept_counts"], sy["baseline_counts"]
    hit = 0
    for w in feas:
        hit += any(counts[c] > base[c] for c in counts if concept_matches(c, w))
    return hit / len(feas)


def uwc_signal(sy, rub):
    """The resource-defect signal, carrying its own evidence link. Emitted
    alongside -- never folded into -- the artifact's adaptivity score."""
    unserv = unservable_weak(sy)
    lv = sy["level"]
    return {
        "id": "resource.unservable_weak_concepts",
        "signal": "UWC",
        "owner": "resource (cross-resource mapping gap), not artifact",
        "level": lv,
        "unservable_concepts": unserv,
        "count": len(unserv),
        "rate": len(unserv) / len(sy["weak_concepts"]) if sy["weak_concepts"] else 0.0,
        "evidence": (
            f"R_state: placement nominated {unserv}; "
            f"R_scope: _SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL['{lv}'] carries "
            f"keys {list(rub._SYLLABUS_RUBRIC_CONCEPT_COUNTS_BY_LEVEL[lv])} -- "
            f"no key joins to the listed concept(s), so no allocation can raise "
            f"their coverage above baseline"),
    }


def eval_syllabus_aa(sy, aa_min: float = AA_MIN) -> bool:
    """Baseline RGDR syllabus verdict (unconditioned AA), for comparison."""
    return bool(X.eval_rgdr_syllabus(sy, aa_min))


def eval_syllabus_aaf(sy, aa_min: float = AA_MIN):
    """AA_f verdict: True = defect flagged, False = pass, None = the adaptivity
    criterion abstains (W_feas empty); UWC carries the finding instead."""
    if X.eval_static_syllabus(sy):
        return True                      # structural failure, AA-independent
    v = aa_feasible(sy)
    if v is None:
        return None
    return v < aa_min


# ---------------------------------------------------------------------------
# Trial construction: the production-realistic draw of rgdr_aa_sampling.py
# ---------------------------------------------------------------------------

def build_pool(rub, n: int, seed: int, mode: str = "all_slots"):
    """Clean syllabi, level round-robin, replicating rgdr_aa_sampling.arm's
    draw sequence exactly (make_syllabus consumes no RNG, so the sequence is
    the n sample() calls and nothing else)."""
    rng = random.Random(seed)
    levels = list(rub.LEVEL_ORDER)
    pool = []
    for t in range(n):
        level = levels[t % len(levels)]
        cand = (X.mappable_weak_concepts(rub, level) if mode == "mappable"
                else list(rub.concepts_for_level(level, track="python")))
        weak = set(rng.sample(cand, 2))
        pool.append((level, X.make_syllabus(rub, level, weak, rng)))
    return pool


def score_condition(rub, pool, defect: str, strength: float, seed: int):
    """Per-instance records for one condition ('clean', 'D5', 'D5inv')."""
    rng = random.Random(seed)            # mutate_adaptivity_miss draws nothing
    recs = []
    for level, clean_sy in pool:
        sy = (clean_sy if defect == "clean" else
              X.mutate_adaptivity_miss(clean_sy, rub, rng, strength,
                                       invert=(defect == "D5inv")))
        recs.append({
            "level": level,
            "n_weak": len(sy["weak_concepts"]),
            "n_feasible": len(feasible_weak(sy)),
            "uwc": len(unservable_weak(sy)),
            "AA": X.adaptivity_alignment(sy),
            "AA_f": aa_feasible(sy),
            "flag_AA": eval_syllabus_aa(sy),
            "flag_AA_f": eval_syllabus_aaf(sy),
            # a mutation that leaves the allocation dict identical to the clean
            # artifact produced no observable defect: no metric can separate them
            "artifact_unchanged": sy["concept_counts"] == clean_sy["concept_counts"],
        })
    return recs


# ---------------------------------------------------------------------------
# Aggregation
# ---------------------------------------------------------------------------

def rnd(v, k=3):
    return None if v is None else round(v, k)


def mean(xs):
    return statistics.mean(xs) if xs else None


def block(rs) -> dict:
    n = len(rs)
    defined = [r for r in rs if r["AA_f"] is not None]
    return {
        "n": n,
        "n_AA_f_defined": len(defined),
        "n_AA_f_undefined": n - len(defined),
        "AA_mean": rnd(mean([r["AA"] for r in rs])),
        "AA_f_mean": rnd(mean([r["AA_f"] for r in defined])),
        "AA_below_1_fraction": rnd(mean([1.0 if r["AA"] < 1.0 else 0.0 for r in rs])),
        "flag_rate_AA": rnd(mean([1.0 if r["flag_AA"] else 0.0 for r in rs])),
        "flag_rate_AA_f_defined_only": rnd(
            mean([1.0 if r["flag_AA_f"] else 0.0 for r in defined])),
        "flag_rate_AA_f_all_instances": rnd(
            mean([1.0 if r["flag_AA_f"] is True else 0.0 for r in rs])),
        "UWC_rate_mean": rnd(mean([r["uwc"] / r["n_weak"] for r in rs])),
        "UWC_count_mean": rnd(mean([float(r["uwc"]) for r in rs])),
    }


def agg(recs, levels) -> dict:
    return {"overall": block(recs),
            "by_level": {lv: block([r for r in recs if r["level"] == lv])
                         for lv in levels}}


def auroc_block(clean_recs, mut_recs) -> dict:
    """Threshold-free separation, clean vs mutated. Definedness of AA_f depends
    only on (weak set, allocation keys), which the mutation leaves untouched, so
    the defined subset is the same instances in both populations and the AA /
    AA_f columns are computed on identical instance sets."""
    idx = [i for i, r in enumerate(clean_recs) if r["AA_f"] is not None]
    und = [i for i, r in enumerate(clean_recs) if r["AA_f"] is None]
    return {
        "AUROC_AA_all_instances": rnd(X.auroc([r["AA"] for r in clean_recs],
                                              [r["AA"] for r in mut_recs]), 4),
        "AUROC_AA_defined_subset": rnd(X.auroc([clean_recs[i]["AA"] for i in idx],
                                               [mut_recs[i]["AA"] for i in idx]), 4),
        "AUROC_AA_f_defined_subset": rnd(X.auroc([clean_recs[i]["AA_f"] for i in idx],
                                                 [mut_recs[i]["AA_f"] for i in idx]), 4),
        # what AA can still tell us on the instances AA_f declines to score:
        # 0.5 means every clean/mutated pair ties, i.e. no discrimination at all
        "AUROC_AA_undefined_subset": rnd(X.auroc([clean_recs[i]["AA"] for i in und],
                                                 [mut_recs[i]["AA"] for i in und]), 4)
        if und else None,
        "n_defined": len(idx),
        "n_undefined": len(und),
        "n_all": len(clean_recs),
    }


def disagreement(clean_recs, mut_recs) -> dict:
    """Where do the two verdicts differ on mutated artifacts, and are the
    differences confined to mutations that changed nothing?"""
    lost, lost_undef, lost_noop, gained = [], 0, 0, 0
    noop, noop_clean_also_flagged, aa_det_on_clean_flagged = 0, 0, 0
    for i, (c, m) in enumerate(zip(clean_recs, mut_recs)):
        if m["flag_AA"] and m["flag_AA_f"] is not True:
            lost.append(i)
            lost_undef += m["flag_AA_f"] is None
            lost_noop += m["artifact_unchanged"]
        if m["flag_AA_f"] is True and not m["flag_AA"]:
            gained += 1
        if m["artifact_unchanged"]:
            noop += 1
            noop_clean_also_flagged += bool(c["flag_AA"])
        if m["flag_AA"] and c["flag_AA"]:
            aa_det_on_clean_flagged += 1
    return {
        "n_flagged_by_AA_not_by_AA_f": len(lost),
        "of_those_AA_f_undefined_abstained": lost_undef,
        "of_those_AA_f_defined_and_passed": len(lost) - lost_undef,
        "of_those_the_mutation_left_the_artifact_identical_to_clean": lost_noop,
        "n_flagged_by_AA_f_not_by_AA": gained,
        "n_mutations_that_left_artifact_identical_to_clean": noop,
        "of_those_AA_also_flags_the_clean_counterpart": noop_clean_also_flagged,
        "n_AA_detections_whose_clean_counterpart_AA_also_flags": aa_det_on_clean_flagged,
        "levels_of_lost_flags": sorted({mut_recs[i]["level"] for i in lost}),
    }


def reproduction_check(rub, n, seed, ref_path: Path) -> dict:
    """Recompute rgdr_aa_sampling.py's two arms and diff against its JSON."""
    out = {"reference_file": str(ref_path), "reference_found": ref_path.exists()}
    ref = (json.loads(ref_path.read_text(encoding="utf-8"))
           if ref_path.exists() else None)
    for mode, arm_key in (("mappable", "mappable"), ("all_slots", "all_slots")):
        recs = score_condition(rub, build_pool(rub, n, seed, mode), "clean", 0.0, seed)
        b = block(recs)
        mine = {"AA_clean_mean": b["AA_mean"],
                "AA_below_1_fraction": b["AA_below_1_fraction"],
                "syllabus_FPR": b["flag_rate_AA"],
                "syllabus_FPR_by_level": {
                    lv: rnd(mean([1.0 if r["flag_AA"] else 0.0
                                  for r in recs if r["level"] == lv]))
                    for lv in rub.LEVEL_ORDER}}
        entry = {"recomputed": mine}
        if ref:
            want = {k: ref["arms"][arm_key][k] for k in mine}
            entry["reference"] = want
            entry["exact_match"] = mine == want
        out[mode] = entry
    return out


# ---------------------------------------------------------------------------
# Printing
# ---------------------------------------------------------------------------

def _f(v, w=8, k=3):
    return f"{'  n/a':>{w}}" if v is None else f"{v:>{w}.{k}f}"


def print_tables(res, levels):
    lv_order = list(levels)

    print("\n" + "=" * 78)
    print("TABLE 1  Clean artifacts: unconditioned AA vs feasibility-conditioned AA_f")
    print("          (weak concepts drawn from all five placement slots)")
    print("=" * 78)
    print(f"{'tier':<14}{'n':>4}{'AA mean':>10}{'AA_f mean':>11}"
          f"{'defined':>9}{'undef':>7}{'UWC rate':>10}{'UWC/inst':>10}")
    c = res["clean"]
    for lv in lv_order + ["OVERALL"]:
        b = c["overall"] if lv == "OVERALL" else c["by_level"][lv]
        name = "OVERALL" if lv == "OVERALL" else LABEL[lv]
        print(f"{name:<14}{b['n']:>4}{_f(b['AA_mean'],10)}{_f(b['AA_f_mean'],11)}"
              f"{b['n_AA_f_defined']:>9}{b['n_AA_f_undefined']:>7}"
              f"{_f(b['UWC_rate_mean'],10)}{_f(b['UWC_count_mean'],10)}")

    print("\n" + "=" * 78)
    print("TABLE 2  Syllabus false-positive rate on clean artifacts (AA >= 0.75)")
    print("=" * 78)
    print(f"{'tier':<14}{'n':>4}{'FPR (AA)':>11}{'FPR (AA_f)':>12}"
          f"{'n defined':>11}{'FPR AA_f/all':>14}")
    for lv in lv_order + ["OVERALL"]:
        b = c["overall"] if lv == "OVERALL" else c["by_level"][lv]
        name = "OVERALL" if lv == "OVERALL" else LABEL[lv]
        print(f"{name:<14}{b['n']:>4}{_f(b['flag_rate_AA'],11)}"
              f"{_f(b['flag_rate_AA_f_defined_only'],12)}{b['n_AA_f_defined']:>11}"
              f"{_f(b['flag_rate_AA_f_all_instances'],14)}")
    print("  FPR (AA_f)   = flagged / instances where AA_f is defined (primary)")
    print("  FPR AA_f/all = flagged / all instances (undefined counted as not")
    print("                 flagged; the abstentions are reported as UWC)")

    print("\n" + "=" * 78)
    print("TABLE 3  Detection on mutated syllabi: AA vs AA_f")
    print("=" * 78)
    print(f"{'condition':<16}{'n':>5}{'det (AA)':>11}{'det (AA_f)':>12}"
          f"{'n defined':>11}{'det AA_f/all':>14}")
    for key, cond in res["conditions"].items():
        b = cond["metrics"]["overall"]
        print(f"{key:<16}{b['n']:>5}{_f(b['flag_rate_AA'],11)}"
              f"{_f(b['flag_rate_AA_f_defined_only'],12)}{b['n_AA_f_defined']:>11}"
              f"{_f(b['flag_rate_AA_f_all_instances'],14)}")
    print("\n  per tier (detection rate, AA -> AA_f on defined instances):")
    for key, cond in res["conditions"].items():
        row = "  ".join(
            f"{LABEL[lv]}: "
            f"{_f(cond['metrics']['by_level'][lv]['flag_rate_AA'],5,2).strip()}->"
            f"{_f(cond['metrics']['by_level'][lv]['flag_rate_AA_f_defined_only'],5,2).strip()}"
            for lv in lv_order)
        print(f"    {key:<12} {row}")

    print("\n" + "=" * 78)
    print("TABLE 4  Threshold-free separation, clean vs mutated (AUROC)")
    print("=" * 78)
    print(f"{'condition':<16}{'AA (all)':>11}{'AA (defined)':>14}"
          f"{'AA_f (defined)':>16}{'AA (undef)':>12}{'n def':>7}{'n und':>7}")
    for key, cond in res["conditions"].items():
        a = cond["auroc"]
        print(f"{key:<16}{_f(a['AUROC_AA_all_instances'],11,4)}"
              f"{_f(a['AUROC_AA_defined_subset'],14,4)}"
              f"{_f(a['AUROC_AA_f_defined_subset'],16,4)}"
              f"{_f(a['AUROC_AA_undefined_subset'],12,4)}"
              f"{a['n_defined']:>7}{a['n_undefined']:>7}")
    print("  AA (undef) = AA's own AUROC restricted to the instances AA_f declines")
    print("               to score; 0.5000 means every clean/mutated pair ties, i.e.")
    print("               AA has no discriminative power there either.")

    print("\n" + "=" * 78)
    print("TABLE 5  Verdict disagreement on mutated artifacts")
    print("=" * 78)
    print(f"{'condition':<16}{'AA yes/AA_f no':>16}{'  abstained':>13}"
          f"{'  no-op':>9}{'  AA_f yes/AA no':>18}{'  no-op total':>14}"
          f"{'  no-op w/ clean flagged':>25}")
    for key, cond in res["conditions"].items():
        d = cond["disagreement"]
        print(f"{key:<16}{d['n_flagged_by_AA_not_by_AA_f']:>16}"
              f"{d['of_those_AA_f_undefined_abstained']:>13}"
              f"{d['of_those_the_mutation_left_the_artifact_identical_to_clean']:>9}"
              f"{d['n_flagged_by_AA_f_not_by_AA']:>18}"
              f"{d['n_mutations_that_left_artifact_identical_to_clean']:>14}"
              f"{d['of_those_AA_also_flags_the_clean_counterpart']:>25}")
    print("  no-op = the mutated syllabus's allocation dict is identical to the clean")
    print("          one, so the mutation produced no observable artifact change and")
    print("          no metric can separate the two. The last column counts the no-op")
    print("          mutants whose clean counterpart AA ALSO flags: on those, AA's")
    print("          'detection' is the same false positive firing twice.")
    print("  AA detections whose clean counterpart AA also flags:")
    for key, cond in res["conditions"].items():
        d = cond["disagreement"]
        b = cond["metrics"]["overall"]
        print(f"    {key:<14} "
              f"{d['n_AA_detections_whose_clean_counterpart_AA_also_flags']:>4}"
              f" of {b['n']} AA detections")

    print("\n" + "=" * 78)
    print("TABLE 6  UWC resource-defect signal vs Section VI-I(ii) mapping gap")
    print("=" * 78)
    g = res["mapping_gap"]
    print(f"{'tier':<14}{'slots':>7}{'unmappable':>12}{'paper':>7}"
          f"{'agree':>7}{'gap frac':>10}{'UWC rate':>10}{'|diff|':>9}")
    for lv in lv_order:
        r = g["by_level"][lv]
        print(f"{LABEL[lv]:<14}{r['placement_slots']:>7}{r['unmappable_count']:>12}"
              f"{r['paper_VI_I_ii_count']:>7}{str(r['agrees']):>7}"
              f"{_f(r['unmappable_fraction'],10)}{_f(r['measured_UWC_rate'],10)}"
              f"{_f(r['abs_diff'],9)}")
    print(f"  exact per-tier agreement with the paper: {g['all_tiers_agree']}")

    print("\n" + "=" * 78)
    print("TABLE 7  Edge case: empty feasible weak set (AA_f undefined, 0/0)")
    print("=" * 78)
    e = res["empty_feasible_set"]
    print(f"{'tier':<14}{'n':>5}{'undefined':>11}{'rate':>9}"
          f"{'expected':>10}{'  convention':<14}")
    for lv in lv_order + ["OVERALL"]:
        r = e["by_level"][lv] if lv != "OVERALL" else e["overall"]
        name = "OVERALL" if lv == "OVERALL" else LABEL[lv]
        print(f"{name:<14}{r['n']:>5}{r['n_undefined']:>11}{_f(r['rate'],9)}"
              f"{_f(r.get('expected_rate'),10)}  excluded, counted in UWC")
    print(f"  {e['convention']}")

    print("\n" + "=" * 78)
    print("TABLE 8  Reproduction check against aa_sampling_results.json")
    print("=" * 78)
    rc = res["reproduction_check"]
    print(f"  reference file present: {rc['reference_found']}")
    for mode in ("mappable", "all_slots"):
        m = rc[mode]
        print(f"  arm '{mode}':  exact match = {m.get('exact_match')}")
        print(f"    recomputed: {json.dumps(m['recomputed'])}")
        if "reference" in m:
            print(f"    reference : {json.dumps(m['reference'])}")

    print("\n" + "=" * 78)
    print("UWC evidence links (first example per tier with a nonempty UWC set)")
    print("=" * 78)
    for ex in res["uwc_evidence_examples"]:
        print(f"  [{LABEL[ex['level']]}] {ex['signal']} count={ex['count']} "
              f"rate={ex['rate']:.2f}  owner={ex['owner']}")
        print(f"    {ex['evidence']}")


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("aa_feasible_results.json"))
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20260804)
    ap.add_argument("--reference", type=Path,
                    default=Path(__file__).parent / "aa_sampling_results.json")
    args = ap.parse_args()

    rub = X.load_rubric_module(args.repo)
    levels = list(rub.LEVEL_ORDER)

    pool = build_pool(rub, args.n, args.seed, mode="all_slots")
    clean = score_condition(rub, pool, "clean", 0.0, args.seed)

    conditions = {}
    for key, defect, s in (("D5 s=0.5", "D5", 0.5),
                           ("D5 s=1.0", "D5", 1.0),
                           ("D5inv s=1.0", "D5inv", 1.0)):
        mut = score_condition(rub, pool, defect, s, args.seed)
        conditions[key] = {"defect": defect, "strength": s,
                           "metrics": agg(mut, levels),
                           "auroc": auroc_block(clean, mut),
                           "disagreement": disagreement(clean, mut)}

    # exact, sampling-free mapping gap + the measured UWC rate beside it
    gap = {"by_level": {}, "paper_claim": PAPER_MAPPING_GAP}
    for lv in levels:
        slots = list(rub.concepts_for_level(lv, track="python"))
        unmap = [c for c in slots if c not in set(X.mappable_weak_concepts(rub, lv))]
        frac = len(unmap) / len(slots)
        measured = mean([r["uwc"] / r["n_weak"] for r in clean if r["level"] == lv])
        gap["by_level"][lv] = {
            "placement_slots": len(slots),
            "unmappable_concepts": unmap,
            "unmappable_count": len(unmap),
            "paper_VI_I_ii_count": PAPER_MAPPING_GAP[lv],
            "agrees": len(unmap) == PAPER_MAPPING_GAP[lv],
            "unmappable_fraction": rnd(frac),
            "measured_UWC_rate": rnd(measured),
            "abs_diff": rnd(abs(measured - frac)),
        }
    gap["all_tiers_agree"] = all(v["agrees"] for v in gap["by_level"].values())

    # edge case bookkeeping: |W| = 2 drawn uniformly from 5 slots, so the
    # expected share of empty feasible sets is C(u,2)/C(5,2) with u unmappable
    def expected_empty(u, slots=5, k=2):
        from math import comb
        return comb(u, k) / comb(slots, k) if u >= k else 0.0

    empty = {"convention": (
        "AA_f undefined (0/0) is reported as undefined: excluded from every "
        "AA_f mean, FPR and AUROC, never imputed as 0.0 or 1.0; the artifact's "
        "adaptivity criterion abstains and the full weak set is counted in UWC."),
        "by_level": {}, "overall": {}}
    for lv in levels:
        rs = [r for r in clean if r["level"] == lv]
        nu = sum(1 for r in rs if r["AA_f"] is None)
        empty["by_level"][lv] = {
            "n": len(rs), "n_undefined": nu,
            "rate": rnd(nu / len(rs)) if rs else None,
            "expected_rate": rnd(expected_empty(
                gap["by_level"][lv]["unmappable_count"]))}
    nu_all = sum(1 for r in clean if r["AA_f"] is None)
    empty["overall"] = {"n": len(clean), "n_undefined": nu_all,
                        "rate": rnd(nu_all / len(clean)), "expected_rate": None}

    # one worked evidence record per tier that has a nonempty UWC set
    examples = []
    for lv in levels:
        for (level, sy) in pool:
            if level == lv and unservable_weak(sy):
                examples.append(uwc_signal(sy, rub))
                break

    res = {
        "script": Path(__file__).name,
        "seed": args.seed,
        "n_per_condition": args.n,
        "aa_threshold": AA_MIN,
        "weak_concept_draw": "all five placement rubric slots (production-realistic)",
        "definition_AA_f": ("|{w in W_feas : allocation(w) > baseline(w)}| / |W_feas|,"
                            " W_feas = weak concepts the instance's own R_scope"
                            " allocation map carries a key for"),
        "definition_UWC": ("|W \\ W_feas| : unservable weak concepts, reported as a"
                           " resource-defect signal with its own evidence link"),
        "clean": agg(clean, levels),
        "conditions": conditions,
        "mapping_gap": gap,
        "empty_feasible_set": empty,
        "uwc_evidence_examples": examples,
        "reproduction_check": reproduction_check(rub, args.n, args.seed,
                                                 args.reference),
    }

    print_tables(res, levels)
    args.out.write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
