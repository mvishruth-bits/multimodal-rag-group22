# CLAUDE.md

Group 22, BITS PCAM* ZG516 Applied Generative AI, Assignment 2 Part A: a multimodal RAG over Indian banking documents
(RBI Master Directions + 20 synthetic PPTX decks). Answers must cite `[document, p.N]` and refuse when there is no evidence.
**Deadline: Mon 30 Nov 2026, 11:59 PM.**

## Working in this repo
- Owner of this checkout: **Vishruth M** (2025paml536). Role: corpus, inventory, metadata ontology, model serving / token counting, E1/E2.
- Remotes: `origin` = fork `mvishruth-bits/multimodal-rag-group22` (push here), `upstream` = group repo `2025paml539-lab/multimodal-rag-group22` (PR target, Kishore merges).
- Flow: `git fetch upstream && git checkout -b vishruth/<topic> upstream/main` → commit → `git push` (goes to origin) → PR from fork into `upstream/main`.
- Repo-local identity is `Vishruth M <2025paml536@wilp.bits-pilani.ac.in>` (matches his earlier commits that the report counts). Don't change it.
- Branch per person, never commit straight to `upstream/main`. Run offline tests before every push.
- Never commit: secrets/`.env`/API keys, raw PDFs (`data/raw/`), indexes (`data/index/`, `~/rag_index`), model files.

## Commands
```bash
# Offline tests (fake LLM + hash embedder; NOT results). Needs numpy etc. — system python3.9 lacks them:
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
python -m unittest discover -s tests -t .
python -m unittest tests.test_guardrails            # single module

streamlit run app/streamlit_app.py                  # demo app (replays recorded lab answers)
python3 scripts/build_corpus.py [--dry-run] [--only AR-01,RBI-03] [--category annual-reports]
    # downloads the 100-doc catalog corpus/indian_banking_rag_100_documents.md (stdlib only, resumable)
    # -> corpus/{category}/{bank}/{year}/{id}.pdf|.html(+.md), manifest corpus/rag100_manifest.csv; files git-ignored
python scripts/run_experiments.py --llm fake --embedder hash --limit 5   # code smoke run only
```
Lab-only (A100, see `docs/LAB_RUNBOOK.md`): `scripts/lab_start.sh qwen3:8b`, `scripts/ingest_corpus.py --embedder st --ocr`,
`scripts/run_experiments.py --embedder st --llm ollama --model qwen3:8b [--experiments E3,E5] [--judge]`.

## Architecture (`src/rag/`)
Ingest: `parsers.py` (PyMuPDF / python-pptx → `Element` with `doc_id, page, modality text|table|image`) → `ocr.py` (rapidocr) →
`chunking.py` → `embedding.py` (all-MiniLM-L6-v2, or hash embedder offline) → `index.py` `HybridIndex` (BM25 + dense + fusion, save/load).
Query: `pipeline.answer_question` = `guardrails.check_input` + `RateLimiter` → `index.search` → `prompts.render_prompt` (Jinja2 in `prompts/*.j2`,
variants v1–v5) → `llm.py` (`OllamaClient`, `HostedOpenAICompatibleClient`, `FakeLLMClient`) → `guard_output`. `memory.py` = conversation memory.
Evaluation: `eval_metrics.py` (Recall@k, MRR, correctness, faithfulness), `auto_eval.py` (LLM judge). `demo.py` feeds the app/notebook.

## Data and results
- `corpus/manifest.csv`, `corpus/doc_metadata.csv`, `ontology.yaml` (Vishruth's). Raw files are not in git.
- Golden set: `eval/golden_<member>.jsonl` (30 questions, dev/test split). Never share golden sets across members for Part B.
- **Every number in the report must come from a lab result file.** Report numbers = `results/final_30/` and `results/e10/` (see `results/README.md`).
  Fake/hash runs never go in `results/`.
- Known caveats to keep honest: top-level `e2_chunking.csv` predates the title fix (rerun before quoting); D147 fails to parse;
  18 extra docs + 20 synthetic decks are **not instructor-approved**; only 2 truly image-based golden questions.

## Lab constraints (don't "fix" these)
Driver 535: PyTorch **2.8.0+cu128** and Ollama **0.12.6** only — never upgrade. `/tmp` is wiped per session. 7 usable CPUs (pin threads).
gpt-oss-20b can't be pulled (HTTP 412) → hosted endpoint via `RAG_LLM_*` env vars, never in files.

## Docs map
README.md (overview, status) · PROJECT_PLAN.md (roles, rubric, demo script timing) · docs/WORK_LOG.md (dated history) ·
docs/HLD.md, LLD.md, constraint_map.md, guardrails.md · report/REPORT_DRAFT.md (+ `report/build_pdf.py`).
