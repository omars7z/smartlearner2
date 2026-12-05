"""The judged partition (rho^judge): per-criterion, evidence-linked LLM scoring.

The core study instantiates rho^det with code. This script instantiates the
SAME criteria with an LLM, one criterion per call, each with only the evidence
its compiled evidence-link names. That makes a controlled comparison possible:

    --protocol holistic       one call, whole artifact, all criteria at once,
                              no evidence attached             [control]
    --protocol per_criterion  one call PER criterion, with that criterion's
                              compiled evidence attached       [RGDR]

Both modes share this script's model, seed, artifacts, mutation operators and
n, so the ONLY difference is the judging protocol and any AUROC gap is
attributable to it. Run both and compare.

NOTE: rgdr_judge_baseline.py (B4 in the paper) is a separate, earlier holistic
run on a DIFFERENT model (openai/gpt-oss-120b via Groq). It is not a controlled
comparison for this script -- use --protocol holistic for that.

It also measures the reproducibility coefficient (RCV): with --repeats > 1 each
criterion is scored repeatedly (Groq at temperature 0;  deployments at their
default temperature, since no temperature is sent), and RCV is the fraction of
criteria whose repeated scores are identical.

  python rgdr_judged.py --repo <smartlearner2> --dry-run --n 2
  python rgdr_judged.py --repo <smartlearner2> --n 20
  python rgdr_judged.py --repo <smartlearner2> --n 5 --repeats 3 --out rcv.json
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X

API_VERSION = "2024-10-21"

_SYSTEM_HOLISTIC = (
    "You are a strict evaluator of placement-test question sets. Score the "
    "given set against ALL of the listed criteria together and return a single "
    "overall quality score. Respond with JSON only: "
    '{"score": <number between 0 and 1>, "justification": "<one sentence>"}'
)

_SYSTEM = (
    "You are scoring ONE evaluation criterion for ONE generated artifact. "
    "You are given the criterion, the exact evidence it was compiled from, and "
    "the artifact. Judge ONLY this criterion against ONLY this evidence; ignore "
    "every other quality dimension. 1.0 means the criterion is fully satisfied, "
    "0.0 means it is violated. Respond with JSON only: "
    '{"score": <number between 0 and 1>, "justification": "<one sentence>"}'
)


# ---------------------------------------------------------------------------
# Provider config ( AI  OpenAI, or Groq)
# ---------------------------------------------------------------------------

def load_env(repo: Path) -> dict:
    env = {}
    p = repo / "backend" / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                env[k.strip()] = v.strip()
    return env


def resolve_provider(repo: Path, override: str | None):
    env = load_env(repo)
    ep = os.environ.get("OPENAI_ENDPOINT") or env.get("OPENAI_ENDPOINT")
    ok = os.environ.get("OPENAI_API_KEY") or env.get("OPENAI_API_KEY")
    dep = override or os.environ.get("OPENAI_DEPLOYMENT") or env.get("OPENAI_DEPLOYMENT")
    if ep and ok and dep:
        url = (f"{ep.rstrip('/')}/openai/deployments/{dep}"
               f"/chat/completions?api-version={API_VERSION}")
        return {"name": dep, "url": url, "headers": {"api-key": ok}, "body_model": None}
    gk = (os.environ.get("GROQ_API_KEY_VALIDATORS") or os.environ.get("GROQ_API_KEY")
          or env.get("GROQ_API_KEY_VALIDATORS") or env.get("GROQ_API_KEY"))
    if gk:
        return {"name": override or "openai/gpt-oss-120b",
                "url": "https://api.groq.com/openai/v1/chat/completions",
                "headers": {"Authorization": f"Bearer {gk}"},
                "body_model": override or "openai/gpt-oss-120b"}
    return None


def call_judge(prov: dict, payload: dict, retries: int = 5,
               system: str = _SYSTEM) -> dict:
    body = {"messages": [{"role": "system", "content": system},
                         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
            "response_format": {"type": "json_object"},
            "max_completion_tokens": 300}
    if prov["body_model"]:
        body["model"] = prov["body_model"]
        body["temperature"] = 0.0
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json", **prov["headers"]}
    for attempt in range(retries):
        try:
            req = urllib.request.Request(prov["url"], data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=90) as r:
                out = json.load(r)
            txt = out["choices"][0]["message"]["content"]
            parsed = json.loads(txt)
            return {"score": max(0.0, min(1.0, float(parsed["score"]))),
                    "justification": str(parsed.get("justification", ""))[:300]}
        except urllib.error.HTTPError as e:
            if (e.code == 429 or 500 <= e.code < 600) and attempt < retries - 1:
                hdr = e.headers.get("retry-after")
                wait = int(hdr) if (hdr and hdr.isdigit()) else min(60, 2 ** (attempt + 1))
                print(f"    HTTP {e.code}; sleeping {wait}s")
                time.sleep(wait)
                continue
            raise SystemExit(f"judge failed HTTP {e.code}: "
                             f"{e.read()[:200].decode(errors='ignore')} -- NOT falling back.")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, KeyError) as e:
            if attempt < retries - 1:
                time.sleep(min(60, 2 ** (attempt + 1)))
                continue
            raise SystemExit(f"judge failed: {type(e).__name__} {e} -- NOT falling back.")
    raise SystemExit("retries exhausted")


# ---------------------------------------------------------------------------
# The judged rubric: the SAME criteria as rho^det, scored by LLM with evidence.
# Weights mirror compile_rubric_questions so the two partitions are comparable.
# ---------------------------------------------------------------------------

def judged_criteria(rub, level, track="python"):
    slots = list(rub.concepts_for_level(level, track=track))
    forbidden = list(rub.forbidden_terms_for_level(level, track=track))
    return [
        {"id": "judge.scope_fit", "weight": 2.0,
         "description": ("No question stem or answer choice introduces material "
                         f"beyond the stated learner level '{level}'."),
         "evidence_key": "scope",
         "evidence": {"level": level, "forbidden_terms": forbidden}},
        {"id": "judge.slot_alignment", "weight": 1.5,
         "description": ("Each question, in order, actually tests the rubric "
                         "concept assigned to its slot."),
         "evidence_key": "slots",
         "evidence": {"rubric_slots_in_order": slots}},
        {"id": "judge.distinctness", "weight": 1.5,
         "description": ("No two question stems are near-duplicates of each "
                         "other; each uses a distinct scenario."),
         "evidence_key": "none", "evidence": {}},
        {"id": "judge.wellformed", "weight": 1.0,
         "description": ("Every question has exactly 4 distinct choices and a "
                         "correct answer that appears among them."),
         "evidence_key": "schema",
         "evidence": {"contract": "5 questions, 4 distinct choices, answer in choices"}},
    ]


def artifact_view(qs):
    return [{"question": q.get("question"), "choices": q.get("choices"),
             "correct_answer": q.get("correct_answer"), "concept": q.get("concept")}
            for q in qs]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("judged_partition_results.json"))
    ap.add_argument("--n", type=int, default=20, help="artifacts per condition")
    ap.add_argument("--repeats", type=int, default=1, help=">1 measures RCV")
    ap.add_argument("--seed", type=int, default=20260804)
    ap.add_argument("--model", default=None, help="deployment / model override")
    ap.add_argument("--conditions", default="clean,D1,D2,D4,D6")
    ap.add_argument("--protocol", choices=["per_criterion", "holistic"],
                    default="per_criterion",
                    help="per_criterion = RGDR (one call per criterion, evidence "
                         "attached); holistic = control (one call, all criteria "
                         "at once, no evidence). Same model/artifacts/seed.")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    prov = None if args.dry_run else resolve_provider(args.repo, args.model)
    if prov is None and not args.dry_run:
        raise SystemExit("No LLM provider configured (OPENAI_ENDPOINT/_API_KEY/"
                         "_DEPLOYMENT or GROQ_API_KEY). Use --dry-run to inspect.")
    if prov:
        print(f"provider: {prov['name']}  ->  {prov['url'].split('?')[0]}")

    rub = X.load_rubric_module(args.repo)
    rng = random.Random(args.seed)
    levels = list(rub.LEVEL_ORDER)
    conditions = args.conditions.split(",")

    mutators = {"D1": X.mutate_scope_violation, "D2": X.mutate_wrong_level,
                "D4": X.mutate_duplication, "D6": X.mutate_structural}

    ckpt = args.out.with_suffix(".checkpoint.json")
    done = json.loads(ckpt.read_text(encoding="utf-8")) if ckpt.exists() else {}
    if done:
        print(f"resuming: { {k: len(v) for k, v in done.items()} }")

    results, rcv_flags, records = {}, [], []
    for cond in conditions:
        per_artifact = list(done.get(cond, []))
        for t in range(args.n):
            level = levels[t % 4]
            qs = X.make_question_set(rub, level, rng)
            if cond == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    level = "beginner"
                    qs = X.make_question_set(rub, level, rng)
                art = mutators[cond](qs, rub, level, rng, 1.0)
            elif cond == "D2":
                art = mutators[cond](qs, rub, level, rng, 1.0)
            elif cond in ("D4", "D6"):
                art = mutators[cond](qs, rng, 1.0)
            else:
                art = qs

            if t < len(done.get(cond, [])):
                continue  # already scored; RNG stream replayed

            crits = judged_criteria(rub, level)

            if args.protocol == "holistic":
                # One call. All criteria at once. No evidence attached.
                payload = {"criteria": [{"id": c["id"], "description": c["description"]}
                                        for c in crits],
                           "artifact": artifact_view(art)}
                if args.dry_run:
                    if t == 0 and cond == conditions[0]:
                        print("--- holistic (single call) ---")
                        print(json.dumps(payload, indent=1)[:900])
                    continue
                scores = [call_judge(prov, payload, system=_SYSTEM_HOLISTIC)["score"]
                          for _ in range(args.repeats)]
                if args.repeats > 1:
                    rcv_flags.append(len(set(scores)) == 1)
                rss_judge = round(statistics.mean(scores), 4)
                per_artifact.append(rss_judge)
                records.append({"condition": cond, "trial": t,
                                "criterion": "holistic", "level": level,
                                "scores": scores})
                print(f"{cond} #{t+1}/{args.n} {level}: holistic={rss_judge}")
                done[cond] = per_artifact
                ckpt.write_text(json.dumps(done), encoding="utf-8")
                continue

            num = den = 0.0
            detail = {}
            for c in crits:
                payload = {"criterion": {"id": c["id"], "description": c["description"]},
                           "evidence": c["evidence"],
                           "artifact": artifact_view(art)}
                if args.dry_run:
                    if t == 0 and cond == conditions[0]:
                        print(f"--- {c['id']} ---")
                        print(json.dumps(payload, indent=1)[:900])
                    continue
                scores = [call_judge(prov, payload)["score"] for _ in range(args.repeats)]
                if args.repeats > 1:
                    rcv_flags.append(len(set(scores)) == 1)
                s = statistics.mean(scores)
                detail[c["id"]] = round(s, 3)
                num += c["weight"] * s
                den += c["weight"]
                records.append({"condition": cond, "trial": t, "criterion": c["id"],
                                "level": level, "scores": scores})
            if args.dry_run:
                continue
            rss_judge = round(num / den, 4)
            per_artifact.append(rss_judge)
            print(f"{cond} #{t+1}/{args.n} {level}: RSS_judge={rss_judge}  {detail}")
            done[cond] = per_artifact
            ckpt.write_text(json.dumps(done), encoding="utf-8")
        results[cond] = per_artifact

    if args.dry_run:
        print("dry run: no API calls made")
        return

    _proto = ("per-criterion, evidence-linked" if args.protocol == "per_criterion"
              else "holistic, no evidence")
    _proto += (f", {args.repeats}-call ensemble (mean)" if args.repeats > 1
               else ("" if args.protocol == "per_criterion" else ", single call"))
    out = {"model": prov["name"],
           "protocol": _proto,
           "seed": args.seed, "n_per_condition": args.n, "repeats": args.repeats,
           "conditions": {}, "records": records}
    clean = results.get("clean", [])
    for cond, vals in results.items():
        row = {"mean_RSS_judge": round(statistics.mean(vals), 3),
               "std": round(statistics.pstdev(vals), 3), "scores": vals}
        if cond != "clean" and clean:
            # defective artifacts should score LOWER, so clean is the positive class
            row["auroc_vs_clean"] = round(X.auroc(clean, vals), 4)
        out["conditions"][cond] = row
    if rcv_flags:
        out["RCV"] = round(statistics.mean([float(x) for x in rcv_flags]), 3)

    args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({c: {k: v for k, v in d.items() if k != "scores"}
                      for c, d in out["conditions"].items()}, indent=1))
    if "RCV" in out:
        print(f"RCV = {out['RCV']}")
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
