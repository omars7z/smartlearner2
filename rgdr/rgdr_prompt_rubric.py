"""B5: a prompt-compiled dynamic rubric baseline (the [wang2026dynamic]-style control).

WHY THIS EXISTS
The core study's rubric baseline (B2) is a *static* generic rubric, which the
framework's own logic predicts will fail. That leaves the paper's central claim
under-tested: is the active ingredient (a) compiling a fresh rubric per instance,
or (b) compiling it from the evaluated system's own *resources*? B5 isolates (a).

DESIGN
B5 is a dynamic, per-instance, LLM-compiled rubric that gets everything RGDR
gets EXCEPT the resource bundle. Concretely:

  compiler input   = the prompt surface the platform's own generator sends
                     (extracted by AST from the generator modules, so it cannot
                     drift from the deployed prompt) + the instance-specific
                     values that prompt renders (level, chapter scope, the
                     ordered rubric concepts, and -- for syllabi -- the named
                     weak concepts) + the output-schema statement.

  withheld         = R_scope's forbidden-term lists (commented OUT of the
                     deployed prompt), the production near-duplicate caps
                     (0.72-0.82, which live in the generation retry loop), the
                     baseline per-concept allocation map, the instance's
                     retrieval set, and the calibrated constants tau/gf_min/aa_min.

  output           = criteria in the SAME executable operator vocabulary rho^det
                     uses, with the model choosing every parameter. Frozen to
                     JSON, then applied deterministically. So the comparison is
                     not LLM-vs-code: both arms end in machine checks over the
                     same artifacts, and the only difference is where the
                     criteria's PARAMETERS come from.

  artifact view    = exactly the fields the output schema declares. R_state
                     fields that the evaluation harness happens to bundle into
                     the syllabus dict (weak_concepts, baseline_counts) are
                     resources, not artifact content, and are withheld from B5.

TWO ARMS
  B5        the honest baseline: criteria the model cannot bind from the prompt
            are recorded as *unbindable* and cannot fire.
  B5-oracle the generosity check: the same LLM-compiled criteria, with every
            unbindable parameter supplied from the resources. If B5-oracle
            recovers B3's detection, the rubric-GENERATION step was never the
            bottleneck -- the resource binding was. That is the experiment.

ARTIFACT IDENTITY
Stage 2 replays the core study's loop with the same seed and the same order of
RNG consumption, so the artifacts are the same objects rgdr_experiment.py
scored. It re-scores B1/B2/Bprod/B3 alongside B5 and ASSERTS they reproduce
results.json exactly; if they do not, artifact identity is broken and the run
aborts rather than reporting a mismatched comparison.

USAGE
  python rgdr_prompt_rubric.py compile --repo <smartlearner2> [--repeats 3]
  python rgdr_prompt_rubric.py apply   --repo <smartlearner2> --baseline results.json
"""
from __future__ import annotations

import argparse
import ast
import json
import random
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X
import rgdr_judged as J

RUBRIC_FILE = Path(__file__).parent / "prompt_rubrics.json"

# ---------------------------------------------------------------------------
# 1. Prompt-surface extraction (AST, so it cannot drift from the deployed code)
# ---------------------------------------------------------------------------

GENERATOR_SOURCES = {
    "questions": ("placement_generator.py", None),
    "lesson": ("lesson_generator.py", "generate_sub_lesson"),
    "syllabus": ("syllabus_generator.py", "generate"),
}


def extract_prompt_surface(repo: Path, artifact: str, min_len: int = 25) -> list[str]:
    """Collect the prompt string literals the generator module sends.

    For placement the prompt lives in module-level constants; for lesson and
    syllabus it is assembled inside one method. We take every string literal in
    the relevant scope above a length floor, which captures the instruction
    text (including 'STUDENT WEAK CONCEPTS (prioritize and expand coverage for
    these)') without hand-copying anything.
    """
    fname, func = GENERATOR_SOURCES[artifact]
    path = repo / "backend" / "app" / "services" / "agents" / fname
    tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    scope: ast.AST = tree
    if func:
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == func:
                scope = node
                break
    out, seen = [], set()
    for node in ast.walk(scope):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            s = " ".join(node.value.split())
            if len(s) >= min_len and s not in seen:
                seen.add(s)
                out.append(s)
    return out


# ---------------------------------------------------------------------------
# 2. The executable operator vocabulary offered to the compiler
# ---------------------------------------------------------------------------
# Deliberately a superset of what rho^det uses, so B5 is never crippled by a
# missing operator: any criterion RGDR expresses, B5 CAN express. What B5 may
# not have is the data to parameterize it.

OPERATORS = {
    "schema_contract": {"n_items": "int", "n_choices": "int",
                        "answer_in_choices": "bool", "distinct_choices": "bool"},
    "exact_duplicate_stems": {},
    "stem_similarity_cap": {"cap": "float 0-1, flag a stem pair above this"},
    "min_stem_length": {"min_chars": "int"},
    "forbidden_terms": {"terms": "list[str]", "fields": "'stem' or 'all'"},
    "required_concept_sequence": {"concepts": "list[str] in slot order"},
    "banned_topics": {"topics": "list[str]"},
    "required_substring": {"text": "str"},
    "min_word_count": {"min_words": "int"},
    "requires_code_block": {},
    "corpus_support_threshold": {
        "min_supported_fraction": "float 0-1",
        "note": "requires a reference corpus; you have no instance retrieval set"},
    "weak_concept_present": {"concepts": "list[str]"},
    "weak_concept_min_count": {"concepts": "list[str]", "min_count": "int"},
    "weak_concept_above_baseline": {
        "note": "requires the level's baseline per-concept allocation map"},
    "min_lessons_per_concept": {"min_count": "int"},
}

# Operators whose parameters cannot be bound from the prompt surface alone.
#
# corpus_support_threshold is DEGRADED rather than skipped: a prompt-compiled
# evaluator has no instance retrieval set, but it does have the track corpus, so
# B5 binds grounding to the whole track corpus -- the most generous binding
# available to it, and exactly the context Table IV measures. B5-oracle binds
# the instance retrieval set instead. That way a 0.00 on D3 cannot be dismissed
# as "B5 had no grounding criterion"; it had one, bound as well as it could be.
#
# weak_concept_above_baseline is strictly unbindable: nothing in the prompt
# surface carries the level's baseline per-concept allocation map, and no
# degraded substitute exists. In the B5 arm it compiles but cannot fire.
DEGRADED = {"corpus_support_threshold"}
UNBINDABLE_STRICT = {"weak_concept_above_baseline"}
UNBINDABLE = DEGRADED | UNBINDABLE_STRICT

_COMPILE_SYSTEM = (
    "You compile an evaluation rubric for ONE artifact type produced by an LLM "
    "agent. You are given the exact prompt text the generator was sent, the "
    "instance-specific values that prompt renders, and the output schema. "
    "Compile the checklist a careful evaluator would use to decide whether a "
    "produced artifact is correct FOR THIS INSTANCE.\n"
    "You must express every criterion using ONLY the operator vocabulary given, "
    "filling in its parameters yourself. Be thorough: include every criterion "
    "the prompt's requirements imply, and choose parameter values you judge "
    "correct. If a criterion matters but you lack the data to parameterize it, "
    "still emit it -- set \"parameters\" to {} and explain in \"needs\".\n"
    'Respond with JSON only: {"criteria": [{"id": "<short id>", "operator": '
    '"<vocabulary key>", "parameters": {...}, "rationale": "<one sentence>", '
    '"needs": "<what data you lacked, or empty string>"}]}'
)


def compile_request(rub, artifact: str, level: str, repo: Path) -> dict:
    """Everything the deployed prompt renders -- and nothing else."""
    payload = {
        "artifact_type": artifact,
        "generator_prompt_text": extract_prompt_surface(repo, artifact),
        "instance": {"level": level},
        "operator_vocabulary": OPERATORS,
    }
    inst = payload["instance"]
    if artifact in ("questions", "syllabus"):
        # The prompt renders the level's chapter scope and its ordered rubric
        # concepts (placement_generator.py:301-302, 325; syllabus_generator.py).
        inst["allowed_scope_for_level"] = str(rub.chapter_scope_for_level(level, track="python"))
        inst["ordered_rubric_concepts"] = list(rub.concepts_for_level(level, track="python"))
    if artifact == "questions":
        inst["output_schema"] = ("5 questions; each: question (string), choices "
                                "(exactly 4 distinct strings), correct_answer "
                                "(exactly matches one choice), concept (verbatim "
                                "rubric concept)")
    if artifact == "lesson":
        inst["output_schema"] = "markdown lesson with a heading and a code block"
        inst["source_material"] = "Python for Everybody (PY4E) course text"
    if artifact == "syllabus":
        inst["output_schema"] = ("JSON syllabus: per-rubric-concept lesson counts "
                                 "(concept_counts: {concept: int})")
        # The syllabus prompt DOES render the learner's weak concepts
        # ("STUDENT WEAK CONCEPTS (prioritize and expand coverage for these)"),
        # so B5 is given them. It is NOT given the baseline allocation map.
        inst["student_weak_concepts"] = "<the two weak concepts named at generation time>"
    return payload


def do_compile(args):
    repo = args.repo
    rub = X.load_rubric_module(repo)
    prov = J.resolve_provider(repo, args.model)
    if not prov:
        raise SystemExit("no LLM provider resolved (need OPENAI_ENDPOINT/_API_KEY/"
                         "_DEPLOYMENT or GROQ_API_KEY)")
    print(f"compiler model: {prov['name']}")
    levels = list(rub.LEVEL_ORDER)
    out = {"model": prov["name"], "repeats": args.repeats,
           "operators": sorted(OPERATORS), "unbindable": sorted(UNBINDABLE),
           "rubrics": {}}
    for artifact in ("questions", "lesson", "syllabus"):
        for level in levels:
            key = f"{artifact}|{level}"
            payload = compile_request(rub, artifact, level, repo)
            reps = []
            for r in range(args.repeats):
                raw = call_compile(prov, payload)
                reps.append(raw)
                ops = sorted({c.get("operator", "?") for c in raw.get("criteria", [])})
                print(f"  {key} rep{r}: {len(raw.get('criteria', []))} criteria {ops}")
            out["rubrics"][key] = reps
    RUBRIC_FILE.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"wrote {RUBRIC_FILE}")
    report_stability(out)


def call_compile(prov: dict, payload: dict, retries: int = 5) -> dict:
    """Same transport as rgdr_judged.call_judge, different response shape."""
    import time
    import urllib.error
    import urllib.request
    body = {"messages": [{"role": "system", "content": _COMPILE_SYSTEM},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 3000}
    if prov["body_model"]:
        body["model"] = prov["body_model"]
        body["temperature"] = 0.0
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json", **prov["headers"]}
    for attempt in range(retries):
        try:
            req = urllib.request.Request(prov["url"], data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=180) as r:
                out = json.load(r)
            parsed = json.loads(out["choices"][0]["message"]["content"])
            crits = [c for c in parsed.get("criteria", []) if c.get("operator") in OPERATORS]
            return {"criteria": crits,
                    "dropped": [c.get("operator") for c in parsed.get("criteria", [])
                                if c.get("operator") not in OPERATORS]}
        except urllib.error.HTTPError as e:
            if (e.code == 429 or 500 <= e.code < 600) and attempt < retries - 1:
                hdr = e.headers.get("retry-after")
                wait = int(hdr) if (hdr and hdr.isdigit()) else min(60, 2 ** (attempt + 1))
                print(f"    HTTP {e.code}; sleeping {wait}s")
                time.sleep(wait)
                continue
            raise SystemExit(f"compile failed HTTP {e.code}: "
                             f"{e.read()[:300].decode(errors='ignore')}")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as e:
            if attempt < retries - 1:
                time.sleep(min(60, 2 ** (attempt + 1)))
                continue
            raise SystemExit(f"compile failed: {type(e).__name__} {e}")
    raise SystemExit("retries exhausted")


def report_stability(store: dict):
    """Compilation stability: RGDR's compiler is deterministic by construction
    (Section IV-B). An LLM compiler at temperature 0 need not be, and that is a
    property a reviewer should see measured rather than assumed."""
    same_ops = same_params = total = 0
    for key, reps in store["rubrics"].items():
        if len(reps) < 2:
            continue
        opsets = [tuple(sorted(c["operator"] for c in r["criteria"])) for r in reps]
        parsets = [json.dumps(sorted(((c["operator"], json.dumps(c.get("parameters", {}),
                                                                sort_keys=True))
                                      for c in r["criteria"])), sort_keys=True)
                   for r in reps]
        total += 1
        same_ops += all(o == opsets[0] for o in opsets)
        same_params += all(p == parsets[0] for p in parsets)
    if total:
        print(f"\ncompilation stability over {store['repeats']} repeats, {total} instances:")
        print(f"  identical operator sets:      {same_ops}/{total} = {same_ops/total:.3f}")
        print(f"  identical operators+params:   {same_params}/{total} = {same_params/total:.3f}")
    return {"instances": total, "identical_operator_sets": same_ops,
            "identical_operators_and_parameters": same_params}


# ---------------------------------------------------------------------------
# 3. Deterministic application of a frozen compiled rubric
# ---------------------------------------------------------------------------

def _fields(q):
    return [str(q.get("question", ""))] + [str(c) for c in q.get("choices", [])]


def apply_criterion(c: dict, artifact_type: str, art, ctx: dict, oracle: bool):
    """Return (fired, evaluated). fired=True means the criterion flags a defect.
    evaluated=False means the criterion could not be bound (B5 arm only)."""
    op = c["operator"]
    p = c.get("parameters") or {}

    if op in UNBINDABLE_STRICT and not oracle:
        return False, False          # compiled and requested, but unbindable

    # ---- question-set operators ----
    if artifact_type == "questions":
        if not isinstance(art, list):
            return True, True
        stems = [str(q.get("question", "")) for q in art]
        if op == "schema_contract":
            n_items = int(p.get("n_items", 5) or 5)
            n_choices = int(p.get("n_choices", 4) or 4)
            if len(art) != n_items:
                return True, True
            for q in art:
                ch = [str(x) for x in q.get("choices", [])]
                if len(ch) != n_choices:
                    return True, True
                if p.get("distinct_choices", True) and len({x.casefold() for x in ch}) != len(ch):
                    return True, True
                if p.get("answer_in_choices", True) and \
                        str(q.get("correct_answer", "")).strip() not in [x.strip() for x in ch]:
                    return True, True
            return False, True
        if op == "exact_duplicate_stems":
            low = [s.lower().strip() for s in stems]
            return len(set(low)) != len(low), True
        if op == "stem_similarity_cap":
            cap = float(p.get("cap", 0.9) or 0.9)
            for i in range(len(stems)):
                for j in range(i):
                    if X.stem_similarity(stems[i], stems[j]) > cap:
                        return True, True
            return False, True
        if op == "min_stem_length":
            m = int(p.get("min_chars", 15) or 15)
            return any(len(s) < m for s in stems), True
        if op == "forbidden_terms":
            terms = [str(t).lower() for t in (p.get("terms") or []) if str(t).strip()]
            if oracle:      # bind from R_scope instead of the model's guess
                terms = [t.lower() for t in
                         ctx["rub"].forbidden_terms_for_level(ctx["level"], track="python")]
            if not terms:
                return False, True
            scan_all = str(p.get("fields", "all")).lower() != "stem"
            for q in art:
                texts = _fields(q) if scan_all else [str(q.get("question", ""))]
                if any(t in " ".join(texts).lower() for t in terms):
                    return True, True
            return False, True
        if op == "required_concept_sequence":
            expected = [str(x) for x in (p.get("concepts") or [])]
            if oracle:
                expected = list(ctx["rub"].concepts_for_level(ctx["level"], track="python"))
            if not expected:
                return False, True
            for i, q in enumerate(art):
                if i < len(expected) and str(q.get("concept", "")) != expected[i]:
                    return True, True
            return False, True
        if op == "banned_topics":
            topics = [str(t).lower() for t in (p.get("topics") or [])]
            blob = " ".join(" ".join(_fields(q)) for q in art).lower()
            return any(t in blob for t in topics if t), True
        return False, True

    # ---- lesson operators ----
    if artifact_type == "lesson":
        md = art if isinstance(art, str) else ""
        low = md.lower()
        if op == "required_substring":
            t = str(p.get("text", "")).lower().strip()
            return (t not in low) if t else False, True
        if op == "min_word_count":
            return len(md.split()) < int(p.get("min_words", 120) or 120), True
        if op == "requires_code_block":
            return "```" not in md, True
        if op == "banned_topics":
            topics = [str(t).lower() for t in (p.get("topics") or [])]
            return any(t in low for t in topics if t), True
        if op == "corpus_support_threshold":
            # B5 binds this to the WHOLE TRACK CORPUS (the best a prompt-compiled
            # evaluator can do); B5-oracle binds the instance retrieval set.
            frac = float(p.get("min_supported_fraction", 0.85) or 0.85)
            ref = ctx["rset"] if oracle else ctx["corpus"]
            gf = X.grounding_fidelity(md, ref, ctx["tau"])
            return gf < frac, True
        return False, True

    # ---- syllabus operators ----
    if artifact_type == "syllabus":
        if not isinstance(art, dict) or not art.get("concept_counts"):
            return True, True
        counts = art["concept_counts"]
        weak = ctx["weak"]                       # named in the generation prompt
        if op == "weak_concept_present":
            for w in weak:
                if not any(_m(c, w) for c in counts):
                    return True, True
            return False, True
        if op == "weak_concept_min_count":
            m = int(p.get("min_count", 2) or 2)
            for w in weak:
                hits = [counts[c] for c in counts if _m(c, w)]
                if hits and max(hits) < m:
                    return True, True
            return False, True
        if op == "min_lessons_per_concept":
            m = int(p.get("min_count", 1) or 1)
            return any(v < m for v in counts.values()), True
        if op == "weak_concept_above_baseline":
            # B5-oracle only: supply the baseline allocation map from R_scope.
            return X.adaptivity_alignment(art) < ctx.get("aa_min", 0.75), True
        return False, True

    return False, True


def _m(concept: str, w: str) -> bool:
    return (w.split(" (")[0].lower() in concept.lower()
            or concept.split(" (")[0].lower() in w.lower())


def eval_b5(rubric: dict, artifact_type: str, art, ctx: dict, oracle: bool,
            disabled: set | None = None, tally: dict | None = None) -> bool:
    """B5 detects the artifact if any bound, enabled criterion fires.

    disabled: criterion keys suppressed by clean-set calibration (the B5-cal
              arm). RGDR gets no such tuning; this is a concession to B5 so a
              high false-positive rate cannot be blamed on miscalibration.
    tally:    optional {criterion_key: fire_count} for diagnostics.
    """
    hit = False
    for c in rubric["criteria"]:
        key = crit_key(artifact_type, c)
        if disabled and key in disabled:
            continue
        fired, _ = apply_criterion(c, artifact_type, art, ctx, oracle)
        if fired:
            if tally is not None:
                tally[key] = tally.get(key, 0) + 1
            hit = True
            if tally is None:
                return True
    return hit


def crit_key(artifact_type: str, c: dict) -> str:
    return f"{artifact_type}|{c['operator']}|{c.get('id', '')}"


def calibrate_on_clean(rubrics, clean_pool, corpus, tau, oracle: bool, rub):
    """Disable every criterion that fires on any clean-by-construction artifact.

    This is the most generous treatment of a prompt-compiled rubric: a real
    deployment would delete a criterion that flags known-good output. It costs
    B5 nothing and removes 'your baseline was miscalibrated' as an objection.
    """
    fired: dict[str, int] = {}
    for (level, qs, lesson, rset, sy, weak) in clean_pool:
        ctx_q = {"rub": rub, "level": level}
        ctx_l = {"rub": rub, "level": level, "rset": rset, "tau": tau, "corpus": corpus}
        ctx_s = {"rub": rub, "level": level, "weak": weak, "aa_min": 0.75}
        eval_b5(rubrics[f"questions|{level}"], "questions", qs, ctx_q, oracle,
                tally=fired)
        eval_b5(rubrics[f"lesson|{level}"], "lesson", lesson, ctx_l, oracle,
                tally=fired)
        eval_b5(rubrics[f"syllabus|{level}"], "syllabus", sy, ctx_s, oracle,
                tally=fired)
    return set(fired), fired


# ---------------------------------------------------------------------------
# 4. Stage 2: replay the core study's loop, adding B5 and B5-oracle
# ---------------------------------------------------------------------------

def do_apply(args):
    repo = args.repo
    store = json.loads(RUBRIC_FILE.read_text(encoding="utf-8"))
    # Use repeat 0 of each compiled rubric as the frozen rubric under test.
    rubrics = {k: v[0] for k, v in store["rubrics"].items()}

    rng = random.Random(args.seed)
    rub = X.load_rubric_module(repo)
    corpus = X.load_python_corpus(repo)
    dl_sents = X.load_dl_sentences(repo)
    tau, _calib = X.calibrate_tau(corpus, dl_sents, rng)
    GF_MIN = 0.85
    levels = list(rub.LEVEL_ORDER)
    N = args.n
    print(f"corpus chunks={len(corpus)} tau={tau}")

    # Three B5 arms, increasingly generous:
    #   B5     as compiled, no tuning
    #   B5cal  criteria that fire on ANY clean artifact are disabled
    #   B5orc  B5cal + every parameter bound from the resources instead of guessed
    # B5cal vs B5orc isolates the resource binding with calibration held fixed;
    # that difference is the claim under test.
    arms = ["B1", "B2", "Bprod", "B3", "B5", "B5cal", "B5orc"]
    B5_ARMS = {"B5": (False, False), "B5cal": (False, True), "B5orc": (True, True)}

    clean_pool = []
    for t in range(N):
        level = levels[t % 4]
        qs = X.make_question_set(rub, level, rng)
        lesson, rset, _src = X.make_lesson(corpus, level, rng)
        weak = set(rng.sample(X.mappable_weak_concepts(rub, level), 2))
        sy = X.make_syllabus(rub, level, weak, rng, adapt_fraction=1.0)
        clean_pool.append((level, qs, lesson, rset, sy, sorted(weak)))

    # Calibration pass: consumes no RNG, so it cannot perturb artifact identity.
    disabled_plain, fired_plain = calibrate_on_clean(
        rubrics, clean_pool, corpus, tau, False, rub)
    disabled_orc, fired_orc = calibrate_on_clean(
        rubrics, clean_pool, corpus, tau, True, rub)
    n_crit = sum(len(r["criteria"]) for r in rubrics.values())
    print(f"clean-set calibration: {len(disabled_plain)}/{n_crit} compiled criteria "
          f"fire on clean artifacts and are disabled in B5cal")
    print(f"  top over-flagging criteria: "
          f"{sorted(fired_plain.items(), key=lambda kv: -kv[1])[:6]}")

    fp = dict.fromkeys(arms, 0)
    for (level, qs, lesson, rset, sy, weak) in clean_pool:
        ctx_q = {"rub": rub, "level": level}
        ctx_l = {"rub": rub, "level": level, "rset": rset, "tau": tau, "corpus": corpus}
        ctx_s = {"rub": rub, "level": level, "weak": weak, "aa_min": 0.75}
        fp["B1"] += (X.eval_schema_questions(qs) or X.eval_schema_lesson(lesson)
                     or X.eval_schema_syllabus(sy))
        fp["B2"] += (X.eval_static_questions(qs) or X.eval_static_lesson(lesson)
                     or X.eval_static_syllabus(sy))
        fp["Bprod"] += (X.eval_prod_questions(qs, rub, level)
                        or X.eval_prod_lesson(lesson) or X.eval_prod_syllabus(sy))
        fp["B3"] += (X.eval_rgdr_questions(qs, rub, level)
                     or X.eval_rgdr_lesson(lesson, rub, level, rset, tau, GF_MIN)
                     or X.eval_rgdr_syllabus(sy))
        for arm, (oracle, cal) in B5_ARMS.items():
            dis = (disabled_orc if oracle else disabled_plain) if cal else None
            fp[arm] += (eval_b5(rubrics[f"questions|{level}"], "questions", qs, ctx_q,
                                oracle, dis)
                        or eval_b5(rubrics[f"lesson|{level}"], "lesson", lesson, ctx_l,
                                   oracle, dis)
                        or eval_b5(rubrics[f"syllabus|{level}"], "syllabus", sy, ctx_s,
                                   oracle, dis))
    fpr = {k: round(v / N, 4) for k, v in fp.items()}
    print(f"FPR: {fpr}")

    by_source: dict[str, list[str]] = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)

    def indomain_pool(src):
        return [u for s, units in by_source.items() if s != src for u in units]

    def run_condition(defect, strength):
        det = dict.fromkeys(arms, 0)
        n_valid = 0
        for t in range(N):
            level, qs, lesson, rset, sy, weak = clean_pool[t]
            ctx_q = {"rub": rub, "level": level}
            ctx_l = {"rub": rub, "level": level, "rset": rset, "tau": tau,
                     "corpus": corpus}
            ctx_s = {"rub": rub, "level": level, "weak": weak, "aa_min": 0.75}
            if defect == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    continue
                art = X.mutate_scope_violation(qs, rub, level, rng, strength)
                kind, ctx = "questions", ctx_q
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level)
                det["B3"] += X.eval_rgdr_questions(art, rub, level)
            elif defect == "D2":
                art = X.mutate_wrong_level(qs, rub, level, rng, strength)
                kind, ctx = "questions", ctx_q
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level)
                det["B3"] += X.eval_rgdr_questions(art, rub, level)
            elif defect in ("D3x", "D3i"):
                pool = dl_sents if defect == "D3x" else indomain_pool(rset[0]["source"])
                art = X.mutate_ungrounded(lesson, pool, rng, strength)
                kind, ctx = "lesson", ctx_l
                det["B1"] += X.eval_schema_lesson(art)
                det["B2"] += X.eval_static_lesson(art)
                det["Bprod"] += X.eval_prod_lesson(art)
                det["B3"] += X.eval_rgdr_lesson(art, rub, level, rset, tau, GF_MIN)
            elif defect == "D4":
                art = X.mutate_duplication(qs, rng, strength)
                kind, ctx = "questions", ctx_q
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level)
                det["B3"] += X.eval_rgdr_questions(art, rub, level)
            elif defect in ("D5", "D5inv"):
                art = X.mutate_adaptivity_miss(sy, rub, rng, strength,
                                               invert=(defect == "D5inv"))
                kind, ctx = "syllabus", ctx_s
                det["B1"] += X.eval_schema_syllabus(art)
                det["B2"] += X.eval_static_syllabus(art)
                det["Bprod"] += X.eval_prod_syllabus(art)
                det["B3"] += X.eval_rgdr_syllabus(art)
            elif defect == "D6":
                art = X.mutate_structural(qs, rng, strength)
                kind, ctx = "questions", ctx_q
                det["B1"] += X.eval_schema_questions(art)
                det["B2"] += X.eval_static_questions(art)
                det["Bprod"] += X.eval_prod_questions(art, rub, level)
                det["B3"] += X.eval_rgdr_questions(art, rub, level)
            for arm, (oracle, cal) in B5_ARMS.items():
                dis = (disabled_orc if oracle else disabled_plain) if cal else None
                det[arm] += eval_b5(rubrics[f"{kind}|{level}"], kind, art, ctx,
                                    oracle, dis)
            n_valid += 1
        return ({k: round(v / n_valid, 4) for k, v in det.items()} if n_valid else {},
                n_valid)

    # The plan MUST mirror rgdr_experiment.main() exactly -- same defects, same
    # order, same strengths -- because every mutate_* call consumes the shared
    # RNG stream. Replaying a subset would silently score DIFFERENT artifacts
    # while the saturated 0.00/1.00 cells still looked like a match.
    strengths = [0.25, 0.5, 1.0]
    plan = {"D1": strengths, "D2": strengths, "D3x": strengths, "D3i": strengths,
            "D4": strengths, "D5": [0.5, 1.0], "D5inv": [1.0], "D6": [1.0]}
    detection = {}
    for defect, s_list in plan.items():
        detection[defect] = {}
        for strength in s_list:
            det, n_valid = run_condition(defect, strength)
            detection[defect][str(strength)] = {**det, "n": n_valid}
            print(f"{defect} s={strength}: {det} (n={n_valid})")

    # ---- artifact-identity check against the committed core study ----------
    verdict = verify_identity(Path(args.baseline), detection, fpr)

    # ---- diagnostics -------------------------------------------------------
    coverage = operator_coverage(store)
    print("\noperator coverage across ALL compilations "
          "(4 levels x %d repeats per artifact type):" % store["repeats"])
    for artifact, ops in coverage.items():
        n_comp = 4 * store["repeats"]
        miss = [o for o in ("forbidden_terms", "corpus_support_threshold",
                            "weak_concept_above_baseline") if ops.get(o, 0) == 0]
        print(f"  {artifact:10s} ({n_comp} compilations): " +
              ", ".join(f"{o}={c}" for o, c in sorted(ops.items(), key=lambda kv: -kv[1])))
        if miss:
            print(f"    NEVER emitted here: {miss}")

    attribution = attribute_fires(rubrics, clean_pool, rub, corpus, dl_sents, tau,
                                  disabled_plain, args.seed)
    print("\nwhich criteria drove B5cal's residual detection "
          "(diagnostic pass, fresh RNG -- not the reported detection):")
    for defect, tally in attribution.items():
        top = sorted(tally.items(), key=lambda kv: -kv[1])[:4]
        print(f"  {defect}: {top if top else 'nothing fired'}")

    out = {"seed": args.seed, "n_per_condition": N, "tau": tau,
           "compiler_model": store["model"], "compiler_repeats": store["repeats"],
           "rubric_source": str(RUBRIC_FILE.name),
           "criteria_per_instance": {k: len(v["criteria"]) for k, v in rubrics.items()},
           "unbindable_requests": unbindable_requests(rubrics),
           "detection": detection, "false_positives": fpr,
           "identity_check": verdict,
           "calibration": {
               "compiled_criteria_total": n_crit,
               "disabled_on_clean": sorted(disabled_plain),
               "disabled_count": len(disabled_plain),
               "clean_fire_counts": fired_plain},
           "operator_coverage": coverage,
           "fire_attribution_diagnostic": attribution,
           "stability": report_stability(store)}
    Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"wrote {args.out}")


def operator_coverage(store: dict) -> dict:
    """For each artifact type, how many of its compilations emitted each operator.

    The question this answers: does the LLM compiler reliably think of the
    criterion families the defects violate? A family it never emits cannot be
    rescued by better parameter binding.
    """
    cov: dict[str, dict[str, int]] = {}
    for key, reps in store["rubrics"].items():
        artifact = key.split("|")[0]
        bucket = cov.setdefault(artifact, {})
        for r in reps:
            for op in {c["operator"] for c in r["criteria"]}:
                bucket[op] = bucket.get(op, 0) + 1
    return cov


def attribute_fires(rubrics, clean_pool, rub, corpus, dl_sents, tau,
                    disabled, seed):
    """Diagnostic: which criteria account for B5cal's residual detection.

    Uses its own RNG so it cannot perturb the reported run's artifact identity.
    The mutants here are therefore NOT the ones scored above -- this pass
    explains a mechanism, it does not produce a reported rate.
    """
    rng = random.Random(seed + 1)
    by_source: dict[str, list[str]] = {}
    for c in corpus:
        by_source.setdefault(c["source"], []).extend(
            u for u in X.split_units(c["text"]) if 60 <= len(u) <= 300)
    out: dict[str, dict] = {}
    for defect in ("D1", "D3i", "D3x", "D5", "D5inv"):
        tally: dict[str, int] = {}
        for (level, qs, lesson, rset, sy, weak) in clean_pool:
            if defect == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    continue
                art = X.mutate_scope_violation(qs, rub, level, rng, 1.0)
                kind = "questions"
                ctx = {"rub": rub, "level": level}
            elif defect in ("D3x", "D3i"):
                pool = (dl_sents if defect == "D3x"
                        else [u for s, us in by_source.items()
                              if s != rset[0]["source"] for u in us])
                art = X.mutate_ungrounded(lesson, pool, rng, 1.0)
                kind = "lesson"
                ctx = {"rub": rub, "level": level, "rset": rset, "tau": tau,
                       "corpus": corpus}
            else:
                art = X.mutate_adaptivity_miss(sy, rub, rng, 1.0,
                                               invert=(defect == "D5inv"))
                kind = "syllabus"
                ctx = {"rub": rub, "level": level, "weak": weak, "aa_min": 0.75}
            eval_b5(rubrics[f"{kind}|{level}"], kind, art, ctx, False,
                    disabled, tally)
        out[defect] = tally
    return out


def unbindable_requests(rubrics: dict) -> dict:
    """How often the LLM compiler asked for a criterion it could not bind --
    the quantitative form of 'it knows what to check but not how to decide it'."""
    tally: dict[str, int] = {}
    for key, r in rubrics.items():
        for c in r["criteria"]:
            if c["operator"] in UNBINDABLE or not (c.get("parameters") or {}):
                tally.setdefault(c["operator"], 0)
                tally[c["operator"]] += 1
    return tally


def verify_identity(baseline: Path, detection: dict, fpr: dict) -> dict:
    """The comparison is only valid if B5 scored the SAME artifacts. Compare the
    replayed B1/B2/Bprod/B3 numbers against the committed core study."""
    if not baseline.exists():
        return {"checked": False, "reason": f"{baseline} not found"}
    base = json.loads(baseline.read_text(encoding="utf-8"))
    mismatches = []
    checked = 0
    for defect, rows in detection.items():
        for strength, row in rows.items():
            ref = base["detection"].get(defect, {}).get(strength)
            if not ref:
                mismatches.append(f"{defect} s={strength}: absent from core study")
                continue
            checked += 1
            for arm in ("B1", "B2", "Bprod", "B3"):
                if abs(row[arm] - ref[arm]) > 1e-9:
                    mismatches.append(
                        f"{defect} s={strength} {arm}: replay {row[arm]} vs core {ref[arm]}")
            if row["n"] != ref["n"]:
                mismatches.append(
                    f"{defect} s={strength} n: replay {row['n']} vs core {ref['n']}")
    for arm in ("B1", "B2", "Bprod", "B3"):
        if abs(fpr[arm] - base["false_positives"][arm]) > 1e-9:
            mismatches.append(f"FPR.{arm}: replay {fpr[arm]} vs core "
                              f"{base['false_positives'][arm]}")
    if mismatches:
        for m in mismatches:
            print(f"  IDENTITY MISMATCH: {m}")
        raise SystemExit("artifact identity broken -- refusing to report a "
                         "comparison on artifacts that differ from the core study.")
    print(f"identity check: replayed B1/B2/Bprod/B3 reproduce the core study "
          f"exactly across all {checked} (defect, strength) cells")
    return {"checked": True, "cells_verified": checked, "mismatches": []}


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("compile", help="LLM-compile the prompt-only rubrics")
    c.add_argument("--repo", type=Path, required=True)
    c.add_argument("--repeats", type=int, default=3)
    c.add_argument("--model", default=None)
    c.set_defaults(func=do_compile)
    a = sub.add_parser("apply", help="deterministically apply the frozen rubrics")
    a.add_argument("--repo", type=Path, required=True)
    a.add_argument("--n", type=int, default=200)
    a.add_argument("--seed", type=int, default=20260804)
    a.add_argument("--baseline", default="results.json")
    a.add_argument("--out", default="prompt_rubric_results.json")
    a.set_defaults(func=do_apply)
    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
