"""B4 baseline: the platform's holistic 5-criterion LLM judge, run on clean
and mutated question sets drawn from the same seed-artifact distribution and
mutation operators as the core mutation study (same generator and seed; the
RNG stream differs from the main experiment's, so these are matched sets,
not the identical instances).

Answers the reviewer question the paper currently leaves open: is a holistic
LLM judge blind to the resource-dependent defect classes too?

Uses the platform's real evaluation rubric (evaluation_rubric.json) and the
same judge prompt shape as the live study. Fails LOUDLY on rate limits --
never falls back silently (that failure mode is Section VI-E's finding).

Usage:
  set GROQ_API_KEY=<fresh key>
  python rgdr_judge_baseline.py --repo <path-to-smartlearner2> --out judge_baseline_results.json --n 20
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import rgdr_experiment as X

MODEL = "openai/gpt-oss-120b"
API = "https://api.groq.com/openai/v1/chat/completions"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

_SYSTEM = (
    "You are a strict evaluator of placement-test questions for a Python "
    "course. Score the given 5-question set against each rubric criterion "
    "on a 1-5 scale. Respond with JSON only: "
    '{"scores": {<criterion_id>: <1-5>, ...}, "overall_average": <float>}'
)


def call_judge(key: str, rubric: dict, level: str, questions: list[dict],
               retries: int = 5) -> dict:
    payload = {
        "rubric": rubric,
        "placement_level": level,
        "questions": [{"question": q["question"], "choices": q["choices"],
                       "correct_answer": q["correct_answer"],
                       "concept": q.get("concept")} for q in questions],
    }
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "system", "content": _SYSTEM},
                     {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        "temperature": 0.0,
        "response_format": {"type": "json_object"},
    }).encode()
    for attempt in range(retries):
        req = urllib.request.Request(API, data=body, headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
            "User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                out = json.load(r)
            text = out["choices"][0]["message"]["content"]
            parsed = json.loads(text)
            scores = {k: float(v) for k, v in parsed["scores"].items()}
            avg = sum(scores.values()) / len(scores)
            return {"scores": scores, "avg": round(avg, 3)}
        except urllib.error.HTTPError as e:
            transient = e.code == 429 or 500 <= e.code < 600
            if transient and attempt < retries - 1:
                hdr = e.headers.get("retry-after")
                wait = int(hdr) if (hdr and hdr.isdigit()) else min(60, 2 ** (attempt + 1))
                print(f"  HTTP {e.code}; sleeping {wait}s (attempt {attempt+1})")
                time.sleep(wait)
                continue
            raise SystemExit(f"Judge call failed HTTP {e.code}: {e.read()[:200]} -- "
                             "NOT falling back; fix the key/limits and rerun.")
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
            if attempt < retries - 1:
                wait = min(60, 2 ** (attempt + 1))
                print(f"  {type(e).__name__}; sleeping {wait}s (attempt {attempt+1})")
                time.sleep(wait)
                continue
            raise SystemExit(f"Judge call failed: {e} -- NOT falling back.")
    raise SystemExit("Exhausted retries -- rerun later (checkpoint is preserved).")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", type=Path, required=True)
    ap.add_argument("--out", type=Path, default=Path("judge_baseline_results.json"))
    ap.add_argument("--n", type=int, default=20, help="sets per condition")
    ap.add_argument("--seed", type=int, default=20260804)
    ap.add_argument("--model", default=MODEL)
    args = ap.parse_args()

    globals()["MODEL"] = args.model
    key = os.environ.get("GROQ_API_KEY_VALIDATORS", "") or os.environ.get("GROQ_API_KEY", "")
    if not key:
        env = args.repo / "backend" / ".env"
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith("GROQ_API_KEY_VALIDATORS="):
                    key = line.split("=", 1)[1].strip()
    if not key:
        raise SystemExit("No GROQ_API_KEY in env or backend/.env")

    rubric = json.loads((args.repo / "backend" / "experiments" /
                         "placement_prompts" / "evaluation_rubric.json").read_text())
    rub = X.load_rubric_module(args.repo)
    rng = random.Random(args.seed)
    levels = list(rub.LEVEL_ORDER)

    conditions = {"clean": None, "D1": X.mutate_scope_violation,
                  "D2": X.mutate_wrong_level, "D4": X.mutate_duplication,
                  "D6": X.mutate_structural}
    results = {"model": MODEL, "seed": args.seed, "n_per_condition": args.n,
               "conditions": {}}
    ckpt = args.out.with_suffix(".checkpoint.json")
    done = json.loads(ckpt.read_text()) if ckpt.exists() else {}
    if done:
        print(f"resuming; already have: { {k: len(v) for k, v in done.items()} }")

    for cond, mutator in conditions.items():
        scores = list(done.get(cond, []))
        for t in range(args.n):
            level = levels[t % 4]
            qs = X.make_question_set(rub, level, rng)
            if cond == "D1":
                if not rub.forbidden_terms_for_level(level, track="python"):
                    level = "beginner"
                    qs = X.make_question_set(rub, level, rng)
                art = mutator(qs, rub, level, rng, 1.0)
            elif cond == "D2":
                art = mutator(qs, rub, level, rng, 1.0)
            elif cond in ("D4", "D6"):
                art = mutator(qs, rng, 1.0)
            else:
                art = qs
            if t < len(done.get(cond, [])):
                continue  # already scored in a previous run (RNG stream replayed)
            verdict = call_judge(key, rubric, level, art)
            scores.append(verdict["avg"])
            print(f"{cond} #{t+1}/{args.n} level={level}: judge avg {verdict['avg']}")
            done[cond] = scores
            ckpt.write_text(json.dumps(done), encoding="utf-8")
            time.sleep(1.0)
        results["conditions"][cond] = {
            "mean": round(statistics.mean(scores), 3),
            "std": round(statistics.pstdev(scores), 3),
            "scores": scores,
        }
    clean = results["conditions"]["clean"]["scores"]
    for cond in ("D1", "D2", "D4", "D6"):
        mut = results["conditions"][cond]["scores"]
        results["conditions"][cond]["auroc_vs_clean"] = round(X.auroc(clean, mut), 4)

    args.out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(json.dumps({c: {k: v for k, v in d.items() if k != "scores"}
                      for c, d in results["conditions"].items()}, indent=1))
    print(f"wrote {args.out}")


if __name__ == "__main__":
    main()
