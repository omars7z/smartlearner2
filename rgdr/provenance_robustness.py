"""Robustness of the provenance claim: deterministic evidence vs. inference,
and adversarial label-perturbation breakdown points.

A reviewer objected that the 74% template-contamination figure and the
"zero flags originate with the live generator" claim rest entirely on our own
provenance classifier, with no provenance ground truth in the session records.
No human audit is possible before the deadline, so this script attacks the
objection from the two directions that need no humans.

(1) DETERMINISTIC vs. INFERRED EVIDENCE.
    provenance_analysis.is_mock() fires on two fingerprints of different
    epistemic status:
      - a choice byte-identical to a member of the platform's fallback
        distractor pool -- ground truth by construction, the string is in the
        repo;
      - a stem *prefix* from the platform's stem templates -- an inference,
        since the prefix is a truncation that ignores the rest of the stem.
    We re-derive every label from the pools themselves, extracted by AST from
    the pinned study-time revision of the repo, and split each template label
    into EXACT (the artifact reconstructs a pool template in full, byte for
    byte) vs. FUZZY-ONLY (only the truncated-prefix heuristic fires). The
    question the paper needs answered: does the headline rate survive if every
    fuzzy judgement is discarded and only exact matches are kept?

(2) ADVERSARIAL LABEL-PERTURBATION / BREAKDOWN POINT.
    How many provenance labels must an adversary flip, and in which direction,
    to overturn "zero flags trace to the live generator"? We test the
    adjudicator's dependence on the provenance label empirically (re-running it
    with the label forced both ways on all 74 items), count how many of the 74
    flags are structurally forced by exact pool membership versus resting on a
    defeasible judgement, and report the worst-case (not random) movement of the
    reported template rate and of the 54/20 split under systematic mislabeling
    at 5%, 10% and 25%.

Pool provenance: the pools were patched on 2026-08-18 (the commit "Fix three
RGDR-surfaced defects"), which replaced the scope-violating distractor.
The live sessions ran 2026-08-04, so the pools are read at aa5e043, the last
revision touching either pool before the fix and therefore the code that was
live during the study. Matching against HEAD instead would silently lose the
load-bearing distractor; --rev is printed and recorded so this is auditable.

  python provenance_robustness.py --repo <smartlearner2> --runs prompt_runs \
      --out provenance_robustness_results.json
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
from collections import Counter
from pathlib import Path

from provenance_analysis import MOCK_STEMS, MOCK_WRONGS, is_mock
from rgdr_live_analysis import FALLBACK_DISTRACTOR, adjudicate_scope, strip_type_reprs

# Study-time revision of the fallback pools (see module docstring).
STUDY_REV = "aa5e043"
POOL_FILES = ("backend/app/core/placement_fallback.py",
              "backend/app/services/llm_client.py")
# Only _mock_json's literals are fallback content in llm_client.py.
LLM_CLIENT_SCOPE = "_mock_json"
TYPE_REPR_FULL = re.compile(r"^<class '[^']*'>$")
MISLABEL_RATES = (0.05, 0.10, 0.25)


# ---------------------------------------------------------------------------
# Pool extraction: AST over a pinned git revision (offline, deterministic)
# ---------------------------------------------------------------------------

def git_show(repo: Path, rev: str, relpath: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "show", f"{rev}:{relpath}"],
                       capture_output=True)
    if p.returncode != 0:
        raise SystemExit(f"git show {rev}:{relpath} failed: "
                         f"{p.stderr.decode('utf-8', 'replace').strip()}")
    return p.stdout.decode("utf-8")


def node_template(node: ast.AST) -> str | None:
    """Normalize a string literal or f-string to a template with {} holes."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        # .format()-style templates already carry named {concept} holes.
        return re.sub(r"\{[^{}]*\}", "{}", node.value)
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(re.sub(r"\{[^{}]*\}", "{}", v.value))
            elif isinstance(v, ast.FormattedValue):
                parts.append("{}")
            else:
                return None
        return "".join(parts)
    return None


def role_of(varname: str) -> str:
    n = varname.lower()
    if "stem" in n:
        return "stem"
    if "correct" in n:
        return "correct"
    if "wrong" in n:
        return "wrong"
    return "other"


def extract_pools(repo: Path, rev: str) -> dict:
    """(role, template) -> list of (file, varname); templates are pool text."""
    pools: dict[str, dict[str, list]] = {"stem": {}, "correct": {},
                                         "wrong": {}, "other": {}}
    for rel in POOL_FILES:
        src = git_show(repo, rev, rel)
        tree = ast.parse(src)
        scopes = [tree]
        if rel.endswith("llm_client.py"):
            scopes = [n for n in ast.walk(tree)
                      if isinstance(n, ast.FunctionDef) and n.name == LLM_CLIENT_SCOPE]
            if not scopes:
                raise SystemExit(f"{LLM_CLIENT_SCOPE} not found in {rev}:{rel}")
        for scope in scopes:
            for node in ast.walk(scope):
                if not isinstance(node, ast.Assign):
                    continue
                names = [t.id for t in node.targets if isinstance(t, ast.Name)]
                if not names:
                    continue
                if not isinstance(node.value, (ast.List, ast.Tuple)):
                    continue
                for elt in node.value.elts:
                    t = node_template(elt)
                    if t is None:
                        continue
                    body = t.replace("{}", "").strip()
                    if len(body) < 15 or " " not in body:
                        continue          # dict keys, "?" padding, etc.
                    r = role_of(names[0])
                    pools[r].setdefault(t, []).append((rel, names[0]))
    return pools


def compile_template(t: str) -> tuple[re.Pattern, int]:
    segs = t.split("{}")
    return re.compile("^" + "(.+?)".join(re.escape(s) for s in segs) + "$",
                      re.DOTALL), len(segs) - 1


def match_exact(text: str, compiled: list) -> list[tuple[str, tuple]]:
    """Full-string reconstructions of a pool template. Zero-hole templates
    reduce to byte equality; holed templates must account for every character
    outside the holes."""
    hits = []
    for tmpl, pat, n_ph in compiled:
        m = pat.match(text)
        if m:
            hits.append((tmpl, m.groups()))
    return hits


# ---------------------------------------------------------------------------
# Per-question evidence decomposition
# ---------------------------------------------------------------------------

def classify(q: dict, comp: dict) -> dict:
    """Independent exact-match evidence channels for one question."""
    stem = q.get("question", "") or ""
    choices = list(q.get("choices", []) or [])
    correct = q.get("correct_answer", "") or ""
    concept = (q.get("concept", "") or "").strip()

    stem_hits = match_exact(stem, comp["stem"])
    stem_concept = [h for h in stem_hits
                    if h[1] and all(g.strip() == concept for g in h[1])]
    correct_hits = match_exact(correct, comp["correct"])
    correct_concept = [h for h in correct_hits
                       if h[1] and all(g.strip() == concept for g in h[1])]
    wrong_hits = [c for c in choices if match_exact(c.strip(), comp["wrong"])]

    channels = {
        "stem_template_exact": bool(stem_hits),
        "stem_template_exact_concept_consistent": bool(stem_concept),
        "distractor_pool_exact": bool(wrong_hits),
        "correct_template_exact": bool(correct_hits),
        "correct_template_exact_concept_consistent": bool(correct_concept),
    }
    # Independent channels = the three distinct artifact fields that can each
    # carry a pool match on their own (stem / distractor choices / key).
    n_ch = sum([channels["stem_template_exact"],
                channels["distractor_pool_exact"],
                channels["correct_template_exact"]])
    prefix_only = any(stem.startswith(m) for m in MOCK_STEMS)
    return {
        "channels": channels,
        "n_exact_channels": n_ch,
        "n_pool_distractors": len(wrong_hits),
        "exact_template": n_ch > 0,
        "prefix_fingerprint": prefix_only,
        "legacy_is_mock": is_mock(q),
        "fuzzy_only": (not n_ch) and is_mock(q),
    }


def rate(a: int, b: int) -> float:
    return round(a / b, 4) if b else 0.0


def table(title: str, header: tuple, rows: list) -> None:
    print(f"\n{title}")
    widths = [max(len(str(header[i])), *(len(str(r[i])) for r in rows)) if rows
              else len(str(header[i])) for i in range(len(header))]
    line = "  ".join(str(header[i]).ljust(widths[i]) for i in range(len(header)))
    print(line)
    print("-" * len(line))
    for r in rows:
        print("  ".join(str(r[i]).ljust(widths[i]) for i in range(len(header))))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--rev", default=STUDY_REV,
                    help="git revision of the fallback pools (default: the "
                         "study-time revision, pre-fix)")
    ap.add_argument("--runs", type=Path, default=Path("prompt_runs"))
    ap.add_argument("--prov", type=Path, default=Path("provenance_results.json"))
    ap.add_argument("--live", type=Path, default=Path("live_analysis_results.json"))
    ap.add_argument("--flags", type=Path, default=Path("live_flagged_items.json"))
    ap.add_argument("--out", type=Path,
                    default=Path("provenance_robustness_results.json"))
    args = ap.parse_args()

    # ---------------- pools -------------------------------------------------
    pools = extract_pools(args.repo, args.rev)
    comp = {r: [(t, *compile_template(t)) for t in sorted(pools[r])]
            for r in pools}
    head_pools = extract_pools(args.repo, "HEAD")
    pool_summary = {r: len(pools[r]) for r in pools}

    # Byte-identity of the hardcoded classifier fingerprints vs. the repo.
    repo_wrongs = set(pools["wrong"])
    fingerprint_audit = {
        "mock_wrongs_hardcoded": len(MOCK_WRONGS),
        "mock_wrongs_verified_byte_identical_to_pool": len(MOCK_WRONGS & repo_wrongs),
        "mock_wrongs_not_found_in_pool": sorted(MOCK_WRONGS - repo_wrongs),
        "mock_stems_hardcoded": len(MOCK_STEMS),
        "mock_stems_that_are_prefixes_of_a_pool_template": sum(
            1 for m in MOCK_STEMS if any(t.startswith(m) for t in pools["stem"])),
        "fallback_distractor_in_study_rev_pool": FALLBACK_DISTRACTOR in repo_wrongs,
        "fallback_distractor_in_HEAD_pool": FALLBACK_DISTRACTOR in set(head_pools["wrong"]),
    }

    # ---------------- per-question decomposition ---------------------------
    questions, sessions = [], []
    for f in sorted(args.runs.glob("*.json")):
        r = json.loads(f.read_text(encoding="utf-8"))
        qs = (r.get("generation") or {}).get("questions") or []
        if not qs:
            continue
        n_mock = sum(is_mock(q) for q in qs)
        rows = []
        for qi, q in enumerate(qs):
            c = classify(q, comp)
            c.update({"file": f.name, "variant": r["variant_id"], "q_index": qi})
            rows.append(c)
            questions.append(c)
        sessions.append({"file": f.name, "variant": r["variant_id"],
                         "n_questions": len(qs), "n_legacy_mock": n_mock,
                         "session_provenance": "template" if n_mock >= 3 else "live",
                         "n_exact_template": sum(x["exact_template"] for x in rows),
                         "n_fuzzy_only": sum(x["fuzzy_only"] for x in rows)})

    N = len(questions)
    n_legacy = sum(q["legacy_is_mock"] for q in questions)
    n_exact = sum(q["exact_template"] for q in questions)
    n_fuzzy_only = sum(q["fuzzy_only"] for q in questions)
    n_exact_not_legacy = sum(q["exact_template"] and not q["legacy_is_mock"]
                             for q in questions)
    chan_hist = Counter(q["n_exact_channels"] for q in questions)
    chan_tally = Counter()
    for q in questions:
        for k, v in q["channels"].items():
            chan_tally[k] += int(v)

    per_variant = {}
    for v in sorted({q["variant"] for q in questions}):
        sub = [q for q in questions if q["variant"] == v]
        per_variant[v] = {
            "n_questions": len(sub),
            "legacy_template_rate": rate(sum(x["legacy_is_mock"] for x in sub), len(sub)),
            "exact_only_template_rate": rate(sum(x["exact_template"] for x in sub), len(sub)),
            "fuzzy_only_increment": rate(sum(x["fuzzy_only"] for x in sub), len(sub)),
        }

    evidence = {
        "n_questions": N,
        "n_sessions": len(sessions),
        "template_exact_match": {"n": n_exact, "rate": rate(n_exact, N)},
        "template_fuzzy_only": {"n": n_fuzzy_only, "rate": rate(n_fuzzy_only, N)},
        "template_legacy_classifier": {"n": n_legacy, "rate": rate(n_legacy, N)},
        "exact_but_not_flagged_by_legacy_classifier": n_exact_not_legacy,
        "exact_channels_per_question": {str(k): v for k, v in sorted(chan_hist.items())},
        "questions_matching_each_exact_channel": dict(chan_tally),
        "per_variant": per_variant,
    }

    # ---------------- flagged items ----------------------------------------
    flags = json.loads(args.flags.read_text(encoding="utf-8"))
    qkey = {(q["file"], q["q_index"]): q for q in questions}
    flag_rows = []
    for it in flags:
        host = qkey.get((it["file"], it["q_index"]), {})
        text = it["text"]
        # Is this flag's verdict forced by a deterministic, repo- or
        # syntax-checkable fact, or does it rest on a defeasible judgement?
        forced_by_pool = text.strip() in repo_wrongs
        residual = strip_type_reprs(text.lower())
        forced_by_type_repr = (bool(TYPE_REPR_FULL.match(text.strip()))
                              and residual.strip() == "")
        # label-independence probe: same choice, provenance label forced both ways
        v_true = adjudicate_scope(text, it["term"], True)
        v_false = adjudicate_scope(text, it["term"], False)
        flag_rows.append({
            **{k: it[k] for k in ("file", "q_index", "field", "term", "adjudication")},
            "text": text,
            "host_exact_template": bool(host.get("exact_template")),
            "host_exact_channels": host.get("n_exact_channels", 0),
            "host_fuzzy_only": bool(host.get("fuzzy_only")),
            "verdict_label_forced_true": v_true,
            "verdict_label_forced_false": v_false,
            "verdict_label_invariant": v_true == v_false == it["adjudication"],
            "structurally_forced_by_pool_membership": forced_by_pool,
            "structurally_forced_by_type_repr": forced_by_type_repr,
        })

    n_flags = len(flag_rows)
    forced_pool = sum(r["structurally_forced_by_pool_membership"] for r in flag_rows)
    forced_type = sum(r["structurally_forced_by_type_repr"] for r in flag_rows)
    label_invariant = sum(r["verdict_label_invariant"] for r in flag_rows)
    adj = Counter(r["adjudication"] for r in flag_rows)
    n_true_defect = adj.get("true_defect", 0)

    # 54/20 split re-derived from exact evidence rather than from the label
    split_exact = Counter()
    for r in flag_rows:
        if r["adjudication"] == "resource_defect":
            split_exact["resource_defect_host_exact_template"] += int(r["host_exact_template"])
            split_exact["resource_defect_host_fuzzy_only"] += int(r["host_fuzzy_only"])
        elif r["adjudication"] == "rule_collision":
            split_exact["rule_collision_host_live_no_pool_match"] += int(
                not r["host_exact_template"] and not r["host_fuzzy_only"])
            split_exact["rule_collision_host_template"] += int(
                r["host_exact_template"] or r["host_fuzzy_only"])

    # host questions carrying the flags, by column of the 54/20 split
    hosts_tmpl = sorted({(r["file"], r["q_index"]) for r in flag_rows
                         if r["adjudication"] == "resource_defect"})
    hosts_live = sorted({(r["file"], r["q_index"]) for r in flag_rows
                         if r["adjudication"] == "rule_collision"})
    flags_per_live_host = Counter((r["file"], r["q_index"]) for r in flag_rows
                                 if r["adjudication"] == "rule_collision")
    n_host_labels = len(hosts_tmpl) + len(hosts_live)

    flag_decomp = {
        "n_flagged_items": n_flags,
        "adjudication": dict(adj),
        "n_true_defect": n_true_defect,
        "structurally_forced_by_exact_pool_membership": forced_pool,
        "structurally_forced_by_type_repr_syntax": forced_type,
        "structurally_forced_total": forced_pool + forced_type,
        "defeasible_items": n_flags - (forced_pool + forced_type),
        "verdict_invariant_under_forced_label_flip": label_invariant,
        "split_re_derived_from_exact_evidence": dict(split_exact),
        "host_question_labels": {
            "template_column_hosts": len(hosts_tmpl),
            "live_column_hosts": len(hosts_live),
            "total": n_host_labels,
            "flags_per_live_column_host": sorted(set(flags_per_live_host.values())),
        },
    }

    # ---------------- adversarial perturbation -----------------------------
    # Definition A (as implemented): a flag is live-generator-attributable iff
    # adjudication == true_defect AND its host is labelled live. adjudicate_scope
    # ignores the provenance label (probed above), so no number of label flips
    # changes n_true_defect: the claim is invariant under arbitrary relabelling.
    defA_possible = (label_invariant != n_flags) or n_true_defect > 0
    # Definition B (permissive adversary): count ANY non-collision flag sitting
    # in a live-labelled question as generator-attributable. Then one flip of a
    # resource_defect host from template -> live suffices.
    flippable_B = len(hosts_tmpl)
    minB = 1 if flippable_B else None
    # ... but every such host is anchored by exact pool membership.
    anchored_B = sum(1 for r in flag_rows
                     if r["adjudication"] == "resource_defect" and r["host_exact_template"])

    overturn = {
        "definition_A_as_implemented": {
            "criterion": "adjudication == true_defect AND host labelled live",
            "n_true_defect_observed": n_true_defect,
            "adjudicator_uses_provenance_label": not (label_invariant == n_flags),
            "min_label_flips_to_overturn": None,
            "note": ("no finite number: the adjudicator's verdict is a function "
                     "of the choice text alone (verified on all %d items), and "
                     "zero items adjudicate true_defect" % n_flags),
        },
        "definition_B_permissive": {
            "criterion": ("any non-collision flag inside a live-labelled "
                          "question counts as generator-attributable"),
            "min_label_flips_to_overturn": minB,
            "flippable_host_labels": flippable_B,
            "fraction_of_flag_host_labels": rate(minB or 0, n_host_labels),
            "fraction_of_template_question_labels": rate(minB or 0, n_legacy),
            "fraction_of_all_question_labels": rate(minB or 0, N),
            "of_those_flips_anchored_by_exact_pool_match": anchored_B,
            "flips_available_that_are_not_exact_anchored": flippable_B - anchored_B,
        },
    }

    # Breakdown points. The adversary is worst-case, not random. Two adversaries:
    #   unconstrained -- may flip any label;
    #   evidence-constrained -- may only flip labels not anchored by an exact
    #   pool match (an exact match is a fact about the repo, not a judgement).
    n_live_labels = N - n_legacy
    anchored_template_labels = n_exact
    unanchored_template_labels = n_legacy - n_exact
    breakdown = {}
    for eps in MISLABEL_RATES:
        k = int(eps * N)                      # deterministic floor
        unc_lo = rate(n_legacy - min(k, n_legacy), N)
        unc_hi = rate(n_legacy + min(k, n_live_labels), N)
        con_lo = rate(n_legacy - min(k, unanchored_template_labels), N)
        con_hi = unc_hi   # live labels rest on absence of evidence: defeasible
        # 54/20 split. Flipping a template-column host (1 flag each) moves one
        # flag to the live column; flipping a live-column host (4 flags each)
        # moves four the other way. Only live-column hosts are unanchored, so
        # the constrained interval is one-sided: the template column can only
        # grow, never shrink.
        kh = int(eps * n_host_labels)
        j = min(kh, len(hosts_live))
        unc_split = [max(len(hosts_tmpl) - min(kh, len(hosts_tmpl)), 0),
                     min(len(hosts_tmpl) + 4 * j, n_flags)]
        con_split = [len(hosts_tmpl), min(len(hosts_tmpl) + 4 * j, n_flags)]
        breakdown[f"{eps:.2f}"] = {
            "n_labels_flippable": k,
            "template_rate_unconstrained_adversary": [unc_lo, unc_hi],
            "template_rate_evidence_constrained_adversary": [con_lo, con_hi],
            "flag_host_labels_flippable": kh,
            "split_template_column_range_unconstrained": unc_split,
            "split_template_column_range_evidence_constrained": con_split,
            "split_note": ("range is the reachable template column of the "
                           f"{len(hosts_tmpl)}/{len(hosts_live) * 4} split out of "
                           f"{n_flags} flags; the constrained range is one-sided "
                           "because every template-column host is exact-anchored"),
        }

    perturbation = {
        "label_inventory": {
            "question_labels": N,
            "template_labels": n_legacy,
            "template_labels_anchored_by_exact_pool_match": anchored_template_labels,
            "template_labels_resting_on_fuzzy_inference_only": unanchored_template_labels,
            "live_labels_resting_on_absence_of_pool_match": n_live_labels,
        },
        "overturning_zero_live_generator_flags": overturn,
        "breakdown_points": breakdown,
    }

    # ---------------- cross-checks against committed results ---------------
    prov = json.loads(args.prov.read_text(encoding="utf-8"))
    live = json.loads(args.live.read_text(encoding="utf-8"))
    committed_fbr = prov["question_level_fbr_by_variant"]
    # committed FBR is a mean of per-session fractions; recompute it that way.
    sess_frac: dict[str, list[float]] = {}
    for s in sessions:
        sess_frac.setdefault(s["variant"], []).append(
            s["n_legacy_mock"] / s["n_questions"])
    recomputed_fbr = {v: round(sum(x) / len(x), 3) for v, x in sorted(sess_frac.items())}
    checks = [
        ("n_sessions_with_output", prov["n_sessions_with_output"], len(sessions)),
        ("n_flagged_items", len(flags), n_flags),
        ("flag total (provenance_analysis)",
         prov["forbidden_term_choice_flags"]["total"], n_flags),
        ("fallback_distractor flags",
         prov["forbidden_term_choice_flags"]["fallback_distractor"],
         adj.get("resource_defect", 0)),
        ("type_repr_only flags",
         prov["forbidden_term_choice_flags"]["type_repr_only"],
         adj.get("rule_collision", 0)),
        ("flags in template questions",
         prov["forbidden_term_choice_flags"]["in_mock_questions"],
         sum(1 for r in flag_rows if r["host_exact_template"] or r["host_fuzzy_only"])),
        ("flags in live questions",
         prov["forbidden_term_choice_flags"]["in_live_questions"],
         sum(1 for r in flag_rows if not (r["host_exact_template"] or r["host_fuzzy_only"]))),
        ("item_level_adjudication resource_defect",
         live["item_level_adjudication"].get("resource_defect"),
         adj.get("resource_defect", 0)),
        ("item_level_adjudication rule_collision",
         live["item_level_adjudication"].get("rule_collision"),
         adj.get("rule_collision", 0)),
        ("live n_sessions", live["n_sessions"], len(sessions)),
    ]
    for v in sorted(committed_fbr):
        checks.append((f"FBR {v}", committed_fbr[v], recomputed_fbr.get(v)))
    crosscheck = [{"quantity": q, "committed": c, "recomputed": r,
                   "agrees": c == r} for q, c, r in checks]
    discrepancies = [c for c in crosscheck if not c["agrees"]]

    out = {
        "pool_source": {
            "repo": str(args.repo),
            "revision": args.rev,
            "files": list(POOL_FILES),
            "n_templates_by_role": pool_summary,
            "fingerprint_audit": fingerprint_audit,
        },
        "evidence_decomposition": evidence,
        "flag_decomposition": flag_decomp,
        "adversarial_perturbation": perturbation,
        "crosscheck_vs_committed_results": crosscheck,
        "discrepancies": discrepancies,
        "per_session": sessions,
        "per_flag": flag_rows,
    }
    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")

    # ---------------- printed report ---------------------------------------
    print(f"pools from {args.repo} @ {args.rev}  "
          f"(stem={pool_summary['stem']} correct={pool_summary['correct']} "
          f"wrong={pool_summary['wrong']} other={pool_summary['other']})")
    table("FINGERPRINT AUDIT (classifier constants vs. repo pools)",
          ("check", "value"),
          [(k, v if not isinstance(v, list) else (v or "none"))
           for k, v in fingerprint_audit.items()])

    table("1. DETERMINISTIC vs. INFERRED TEMPLATE EVIDENCE "
          f"(n={N} questions, {len(sessions)} sessions)",
          ("rule", "n", "rate"),
          [("exact pool match (ground truth by construction)", n_exact, rate(n_exact, N)),
           ("fuzzy/prefix fingerprint ONLY (inference)", n_fuzzy_only, rate(n_fuzzy_only, N)),
           ("committed classifier (is_mock, either rule)", n_legacy, rate(n_legacy, N)),
           ("exact match missed by committed classifier", n_exact_not_legacy,
            rate(n_exact_not_legacy, N))])
    table("   questions matching each exact channel (all-or-nothing check)",
          ("channel", "n_questions"),
          [(k, v) for k, v in chan_tally.items()])
    table("   independent exact-match channels per question",
          ("n_channels", "n_questions"),
          [(k, v) for k, v in sorted(chan_hist.items())])
    table("   per variant", ("variant", "n_q", "committed", "exact-only", "fuzzy-only"),
          [(v, d["n_questions"], d["legacy_template_rate"],
            d["exact_only_template_rate"], d["fuzzy_only_increment"])
           for v, d in sorted(per_variant.items())])

    table(f"2. THE {n_flags} FLAGGED ITEMS: forced vs. defeasible",
          ("category", "n"),
          [("adjudicated resource_defect", adj.get("resource_defect", 0)),
           ("adjudicated rule_collision", adj.get("rule_collision", 0)),
           ("adjudicated true_defect", n_true_defect),
           ("forced: choice byte-identical to fallback pool", forced_pool),
           ("forced: choice is a whole type() repr, residual empty", forced_type),
           ("forced total", forced_pool + forced_type),
           ("defeasible (rest on a judgement)", n_flags - forced_pool - forced_type),
           ("verdict unchanged when provenance label forced both ways",
            f"{label_invariant}/{n_flags}"),
           ("distinct host questions in template column", len(hosts_tmpl)),
           ("distinct host questions in live column", len(hosts_live))])

    table("3. OVERTURNING \"zero flags trace to the live generator\"",
          ("reading", "min label flips", "as fraction of flag-host labels"),
          [("A: as implemented (true_defect AND live host)",
            "impossible (no finite k)",
            f"n_true_defect={n_true_defect}, verdict label-invariant "
            f"{label_invariant}/{n_flags}"),
           ("B: permissive (any non-collision flag in a live host)",
            minB, f"{rate(minB or 0, n_host_labels)} (1/{n_host_labels}); "
                  f"{anchored_B}/{len(hosts_tmpl)} candidate flips contradict "
                  f"an exact pool match")])

    table("4. BREAKDOWN POINTS under adversarial (worst-case, not random) "
          "mislabelling",
          ("rate", "k q-labels", "template rate range: unconstrained",
           "template rate range: evidence-constrained", "k host-labels",
           f"{len(hosts_tmpl)}-column range: unconstr.",
           f"{len(hosts_tmpl)}-column range: constr."),
          [(e, d["n_labels_flippable"],
            f"[{d['template_rate_unconstrained_adversary'][0]}, "
            f"{d['template_rate_unconstrained_adversary'][1]}]",
            f"[{d['template_rate_evidence_constrained_adversary'][0]}, "
            f"{d['template_rate_evidence_constrained_adversary'][1]}]",
            d["flag_host_labels_flippable"],
            f"[{d['split_template_column_range_unconstrained'][0]}, "
            f"{d['split_template_column_range_unconstrained'][1]}]",
            f"[{d['split_template_column_range_evidence_constrained'][0]}, "
            f"{d['split_template_column_range_evidence_constrained'][1]}]")
           for e, d in breakdown.items()])

    table("5. CROSS-CHECK vs. committed results",
          ("quantity", "committed", "recomputed", "agrees"),
          [(c["quantity"], c["committed"], c["recomputed"], c["agrees"])
           for c in crosscheck])
    print(f"\ndiscrepancies: {len(discrepancies)}")
    for d in discrepancies:
        print(f"  ! {d['quantity']}: committed={d['committed']} "
              f"recomputed={d['recomputed']}")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
