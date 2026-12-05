# RGDR: experiment code and results

RGDR (Resource-Grounded Dynamic Rubrics) evaluates personalized artifacts produced by an
LLM agent. For each instance, it compiles a rubric from the same resources that grounded
generation, and splits that rubric into deterministic (`det`) and LLM-judged (`judge`)
criteria. This folder holds the scripts, result files and run logs behind the IEEE TLT
article. The testbed is the SmartLearner app in this repository.

## Contents

- `rgdr_*.py`, `analyze_prompt_runs.py`, `provenance_*.py`: experiment and analysis scripts
- `*.json`: the result files reported in the paper (absolute local paths replaced with `<repo>`)
- `prompt_runs/`: the 36 live placement-generation session files (generated 2026-08-04)
- `*.log`: console logs of the LLM-judge runs (B4 and judged partition), kept as a record of the runs
- Resume checkpoints (`*.checkpoint.json`) are not included. Each run's final JSON is.

## Requirements

- Python 3.11 (tested with 3.11.3). The scripts use only the standard library, with one
  exception: scripts that read the Deep Learning slides import `pypdf`
  (`pip install pypdf==6.9.2`, the version pinned in `backend/requirements.txt`).
- Every script takes the repository root as `--repo` (or as the first positional argument for
  `rgdr_running_example.py` and `rgdr_d3_length.py`). The scripts read
  `backend/app/core/placement_rubric.py`, `backend/data/books/`, `backend/app/` fallback
  resources and `backend/experiments/placement_prompts/`.
- Scripts write their outputs to the **current working directory**, under the same file names
  as the shipped results. Run them from a scratch directory to compare against the shipped
  files. Running them from inside `rgdr/` overwrites the shipped files.

## Study-time testbed version (aa5e043)

All results were produced against testbed commit **`aa5e043`**. A later commit ("Fix three
RGDR-surfaced defects") fixed three defects that RGDR surfaced, in `placement_fallback.py`, `placement_validator.py`,
`placement_generator.py` and `llm_client.py`. Scripts that read those files (the live and
provenance analyses in particular) give different numbers against later commits. To
reproduce the study-time results, point `--repo` at a checkout of `aa5e043` and run the
scripts from this folder:

```bash
git worktree add ../smartlearner2-aa5e043 aa5e043     # study-time testbed, side by side
mkdir -p /tmp/rgdr-out && cd /tmp/rgdr-out             # any scratch directory
python <repo>/rgdr/rgdr_experiment.py --repo <path-to>/smartlearner2-aa5e043
```

Below, `<repo>` is the path given to `--repo`, and `R=<repo>/rgdr`.

## Paper section → script → result file

Default seed is `20260804` everywhere. "Key" marks steps that call an LLM API.

| Paper (TLT version) | Command | Result file(s) | Key |
|---|---|---|---|
| Defect detection (Table: detection) | `python $R/rgdr_experiment.py --repo <repo> --n 200` | `results.json` | no |
| — Wilson 95% bounds | `python $R/rgdr_stats.py --results results.json` (prints to stdout) | from `results.json` | no |
| — multi-seed stability, low-strength probe | `python $R/rgdr_robustness.py --repo <repo>` | `robustness_results.json` | no |
| Worked example (Table: example) and det timing | `python $R/rgdr_running_example.py <repo>` | `running_example.json` | no |
| Is dynamic compilation sufficient? (B5) | `python $R/rgdr_prompt_rubric.py compile --repo <repo> --repeats 3`, then `python $R/rgdr_prompt_rubric.py apply --repo <repo> --baseline results.json` | `prompt_rubrics.json`, `prompt_rubric_results.json` | compile: yes; apply: no |
| Graded corruption (Table: graded, top) | `rgdr_experiment.py` as above (`metric_means`, `rss_det`), plus `python $R/rgdr_d3_length.py <repo>` | `results.json`, `d3_length_results.json` | no |
| Resource ablation and evaluation context (Table: graded, bottom) | `python $R/rgdr_ablation.py --repo <repo> --out ablation_results.json` | `ablation_results.json`; `ablation_genconst_results.json` is a second run of the same script that adds the `-genconst` arm | no |
| Holistic judge baseline (B4) | `python $R/rgdr_judge_baseline.py --repo <repo> --n 20 --out judge_baseline_results.json`, then `python $R/rgdr_b4_ci.py --results judge_baseline_results.json` | `judge_baseline_results.json`, `judge_baseline_ci.json`, `b4_run.log` | yes |
| Judged partition (Table: judged) | `python $R/rgdr_judged.py --repo <repo> --n 20` (per-criterion); `--protocol holistic --out judged_holistic_control.json`; `--protocol holistic --repeats 2 --out judged_holistic_ensemble.json` | `judged_partition_results.json`, `judged_holistic_control.json`, `judged_holistic_ensemble.json`, `run_pc.log`, `run_h1.log`, `run_h2.log` | yes |
| — RCV | `python $R/rgdr_judged.py --repo <repo> --n 6 --repeats 3 --conditions clean,D1 --out judged_rcv.json` | `judged_rcv.json` | yes |
| — judge repeats | `rgdr_judged.py` with `--repeats 2` (per-criterion, holistic) and `--repeats 4` (holistic ensemble), `--out *_repeats.json` | `judged_*_repeats.json` | yes |
| — comparison, CIs, repeat intervals | `python $R/rgdr_judged_compare.py --out judged_compare_results.json`; `python $R/rgdr_b4_ci.py --results <file>`; `python $R/rgdr_judged_repeats.py` (run where the judged JSONs are) | `judged_compare_results.json`, `*_ci.json`, `judged_repeats_results.json` | no |
| Evaluation cost (Table: cost) | det time: `ms_per_instance_all3` from `rgdr_running_example.py`; calls per artifact follow from the protocols in `rgdr_judged.py`, `rgdr_judge_baseline.py` and `rgdr_prompt_rubric.py` | `running_example.json` | no |
| What the mapping gap costs (AA) | `python $R/rgdr_aa_sampling.py --repo <repo> --out aa_sampling_results.json`; `python $R/rgdr_aa_feasible.py --repo <repo> --out aa_feasible_results.json` | `aa_sampling_results.json`, `aa_feasible_results.json` | no |
| Does RGDR over-flag real generations? | `python $R/rgdr_live_analysis.py --repo <repo> --runs $R/prompt_runs`; `python $R/provenance_analysis.py --runs $R/prompt_runs`; `python $R/provenance_robustness.py --repo <repo> --runs $R/prompt_runs --out provenance_robustness_results.json` | `live_analysis_results.json`, `live_flagged_items.json`, `provenance_results.json`, `provenance_robustness_results.json` | no |
| Cross-track replication (Deep Learning track) | `python $R/rgdr_crosstrack.py --repo <repo> --out crosstrack_results.json` | `crosstrack_results.json` | no |
| Live generation study | analysis: `python $R/analyze_prompt_runs.py --repo <repo> --runs $R/prompt_runs`. The sessions were generated with `backend/scripts/run_placement_prompt_experiments.py` (manifest: `prompt_experiment_manifest.json`) | `prompt_variant_results.json`, `prompt_runs/` | analysis: no; regeneration: yes |
| Porting cost / beyond education | `python $R/rgdr_portability.py --repo <repo> --out portability_results.json` | `portability_results.json` | no |

Notes:
- **FPVR and MRI** (first-pass validation rate, mean repair iterations) are defined in the
  paper but **not measured** in this study. No script computes them.
- Wilson bounds are not stored in a separate file. `rgdr_stats.py` prints them from `results.json`.
- `rgdr_human_study.py` is a rating instrument with its analysis code. It contains no ratings,
  and no human-agreement results are reported or shipped.
- LLM runs are not bit-reproducible. Re-running a "Key" step gives a new sample, so compare
  it with the shipped JSON within the reported intervals.

## API keys

Only these steps call an LLM API:

- **B4 holistic judge** (`rgdr_judge_baseline.py`): `GROQ_API_KEY_VALIDATORS` or `GROQ_API_KEY`.
- **Judged criteria** (`rgdr_judged.py`, and `rgdr_prompt_rubric.py compile`): an
  OpenAI-compatible chat endpoint (configured as read by `resolve_provider()` in
  `rgdr_judged.py`), or a Groq key as above. `rgdr_judged.py --dry-run` shows what would be
  sent without calling anything.
- Regenerating `prompt_runs/` needs the app's own LLM key (`GROQ_API_KEY`).

Put keys in environment variables or in `backend/.env`. **`backend/.env` is ignored by git
and must never be committed.** Copy `backend/.env.example` to `backend/.env` and fill in
the variable names above.

## Deep Learning slides and the retrieval index

`backend/data/books/deep_learning/dl_*.pdf` are lecture slides used with the author's
permission. Their own text forbids modification or redistribution without permission. They
are **not included in the GitHub release zip or the Zenodo archive** (`.gitattributes`,
`export-ignore`) and **must be obtained from the author**. Without them, the scripts that read
the slides cannot reproduce the D3 cross-domain pool or the cross-track results. These are
`rgdr_experiment.py`, `rgdr_ablation.py`, `rgdr_robustness.py`, `rgdr_d3_length.py`,
`rgdr_crosstrack.py`, `rgdr_portability.py`, `rgdr_prompt_rubric.py` and
`rgdr_human_study.py`. Their shipped result JSONs are complete.

The RGDR scripts do **not** read the prebuilt index. They re-chunk the source texts
themselves with the production settings (180-word windows, 30-word overlap). The index
(`backend/vector_db/chunks.pkl`, `faiss.index`) is used only by the running app. It embeds
both PY4E and slide text, so it is also excluded from the archive. To rebuild it after
placing the slides in `backend/data/books/deep_learning/`:

```bash
cd backend
pip install -r requirements.txt      # needs pypdf, sentence-transformers, faiss-cpu
python data_pipeline/pdf_chunker.py  # writes backend/vector_db/{faiss.index,chunks.pkl,index_summary.json}
```
