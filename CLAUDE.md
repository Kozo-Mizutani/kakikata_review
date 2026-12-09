# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

**Kakikata Review** (書き方レビュー; renamed from `docreview` on 2026-12-08) — a Python tool that reviews students' papers/reports (.txt/.docx/.pdf) in a "work directory" with a **local** LLM (OpenAI-compatible Chat Completions), checks references against fetched web sources, and writes per-student result files (Markdown by default, Word optional) plus `result/summary.csv`.

Naming: in document prose always write the general name "Kakikata Review"; use `kakikata_review` only for the package/repository/file names and `kakikata-review` only for the command.

**The authoritative spec is `docs/dev/specification.md`** (Japanese). Read it before implementing or changing behavior; update it when a design decision changes. The internal design (modules, data structures, budgets, LLM task list, fetch rules) is in `docs/dev/design.md`; keep it in sync with code changes. The user's original requirements are in `docs/dev/requirements-original.md`. User-facing docs are in `docs/manual/` (overview, related-work, install, user, configuration, operation, and file guides profile, style-rules, rubric); when a config key is added or changed, update `docs/manual/configuration.md` and `examples/kakikata_review.example.yaml` too.

## Hard constraints (from agreed design / public commitments)

- **Bot identity is per-operator config, never hard-coded**: `agent.name` / `agent.version` / `agent.info_url` (spec 9.5). If unset, no web fetching or Crossref at all (`Config.web_enabled`). UA = `Mozilla/5.0 (compatible; {name}/{version}; +{info_url})`, robots.txt name = `agent.name`. Operators publish a policy page made by hand from `agent-info/template.html` (no generator). Operator-specific files (an operator's config and published policy page) are **never** put in this repo; in the dev environment they live in the separate private repo `local/lab/` (see `CLAUDE.local.md`), and `test_operator_config_matches_published_page` checks them when present.
- **Web access must comply with the policy page** (fixed behaviour described in the template, enforced in `references.Fetcher`): robots.txt check also on redirect targets, ≥1.0 s between requests to the same host and at most one request at a time per host (different hosts may run in parallel up to `references.fetch_concurrency`, hard cap `MAX_FETCH_CONCURRENCY` = 8), fetch only the URL/DOI written in the document (never follow links / crawl), ports 80/443 only, never work around 403, skip `agent.excluded_hosts`. Internal safety cap per host per document = 2 × `agent.published_max_pages` (default 30) — keep this number **out of** the policy pages. If fetch behaviour changes, update the template, the operator's page in `local/lab/` (with 改定歴), and the spec.
- Crossref: public pool, **no contact info/mailto**, 1 req/s, concurrency 1, honor 429/rate-limit headers. "Not found in Crossref" is never a finding. Abstracts go to the LLM only, never into output files.
- LLM is local-only; context length is user-selectable (150k/256k/1M).
- No rubric → no rubric levels / overall grade / comment anywhere (result files or CSV).
- A student with multiple target files is **not reviewed**; just record that (with file names).
- Outputs: `result/<学籍番号>.md` by default (`output.format` / `--format`: `md` | `docx` | `both`; same content in both), `result/summary.csv` (UTF-8 BOM). All result/_work files are written via `workspace.atomic_write()` (temp file + `os.replace`). Logs/intermediates: `_work/logs/run_<runid>.log`, `_work/<学籍番号>/<runid>/` (kept per run). Fetched reference bodies saved by default (`references.save_sources`); LLM I/O not saved by default (`logging.save_llm_io`).
- Positions: page number when available, otherwise paragraph/line numbers.
- Do not depend on a particular model's habits (spec 7.4): control output size generically — group similar issues into one finding with up to 3 example positions (`others`; students re-check the rest themselves), compact JSON, `max_findings_per_call` + `more` continuation, salvage truncated JSON (`salvage_json`), split the range when nothing can be salvaged. Never cap the total number of findings. Model-specific settings (`llm.extra_body`, e.g. disabling thinking) are optional, never required.
- Review uses the "reading notes" method by default (spec 7.3): pass 1 sequential note-taking (page summaries, terms/variants, abbreviations, numbers, figures, claims) → pass 2 per-range review with the whole-document notes → pass 3 cross-document consistency candidates, each confirmed against the original text before becoming a finding. Notes also feed rubric evaluation and the docx appendix 用語・表記一覧. Optional style-rules files (spec 8.4).

## Design notes

- Operator-specific files (an operator's config and published policy page), trial data and development notes are never committed: keep them out of the repository (`/local/` and `CLAUDE.local.md` are git-ignored for this).
- No GUI in this phase. A future native GUI (C# etc.) will drive the Python engine as a child process (spec 14.2): keep all logic in a library `run()` with a progress callback; CLI is a thin wrapper that can emit JSON Lines events on stdout (`--events jsonl`), accepts `cancel` on stdin, uses defined exit codes, and forces UTF-8 stdio. Code must also work on Windows (paths, encodings).

## Commands

```bash
pip install -e '.[dev]'                     # in a virtual environment
pytest                                       # all tests (fake LLM + local HTTP server; no network/LLM needed)
pytest tests/test_extract.py -k docx         # single test
kakikata-review <workdir> --dry-run --json         # detect targets without calling the LLM
kakikata-review --validate --json                  # check config + LLM connection
kakikata-review --show-config --json               # effective config incl. derived char budgets
```

## Architecture (package `src/kakikata_review/`, src layout; tests in `tests/`)

- `runner.run()` is the single entry point for a whole run (used by `cli.py`; the future GUI calls the CLI). It creates `RunPaths` (`workspace.py`: run id, `result/`, `_work/`, log file, `record()` which logs every written file and emits `file_written`), discovers students (`discover.py`), then calls `Reviewer.review_student()` per student and writes the result files (md/docx) and CSV (`report.py`).
- `review.py` (`Reviewer`) runs the per-student pipeline: `extract` → `chunking` → reading-notes stages (notes mode) or plain chunk review (simple mode) → `consistency.check_consistency` (stage 3) → `refcheck.check_references` → findings numbering (`model.py`) → optional rubric evaluation. Errors are caught per student; `Cancelled` propagates.
- `extract.py` models documents as `Block`s (docx paragraph/table row, txt line, pdf text block) with optional page; `Document.position()` formats locations, `render()` produces the LLM text with `=== p.X ===` headers and `[n]` block numbers.
- Budgets come from `Config` properties (`llm.max_input_chars`, `review_chars`, `overall_chars`, `source_chars`), derived from context length / output tokens (spec 7.2).
- `notes.py`: merge/compress/render reading notes, mechanical variant & style-rule detection, glossary. `prompts.py`: every LLM prompt (all JSON-returning). `llm.py`: OpenAI-compatible client; review code depends only on the `ChatModel` protocol (`chat_json(messages, task)`), and tests' `FakeLLM` (tests/conftest.py) answers by `task` prefix, so keep task names stable (`review+notes`, `notes{n}`, `review{n}`, `consistency:global`, `consistency:verify{n}`, `references:parse{n}`, `references:verify:{label}`, `rubric`).
- `refcheck.py`: per document — provided materials first (`localrefs.LocalRefs`, student's `refs/` folder: match by file-name number → URL/DOI in the file → title; matched refs are never fetched), then fetching grouped by host in parallel (`fetch_concurrency`), then LLM verification in parallel (`Config.verify_workers` = `verify_concurrency_per_llm` × number of LLM servers); per-ref work areas (`_Item`) are merged in order so output does not depend on concurrency. `discover.py` excludes `refs/` from targets.
- `llm.py`: `LLMClient` accepts several servers (`llm.base_url` comma-separated or a YAML list; same model and API key) and sends each call to the least-busy one, retrying on another server on connection/temporary errors.
- `references.py`: `Fetcher` enforces the agent-info rules (manual redirects with per-hop port/robots checks, per-host lock + delay, `HostCounter` cap, Crossref lock + 429 handling). Tests relax `Fetcher.ALLOWED_PORTS` and `references.MIN_PER_HOST_DELAY` via monkeypatch only — never make these user-configurable.
- Profiles (`src/kakikata_review/profiles/*.yaml`), style rules (`src/kakikata_review/style_rules/*.yaml`) and rubrics (YAML/CSV) are loaded by `profiles.py` (sample files in `examples/`: config, `profiles/`, `style_rules/`, `rubrics/`; the manual's examples in `docs/manual/profile.md` / `style-rules.md` / `rubric.md` are copies of these files — keep them identical); `./profiles/` and `./style_rules/` in the CWD override built-ins.

Status (2026-12-08): implementation complete and tested with a fake LLM / stub server; first trials with real local LLMs done (output-size control and inline-source handling added as a result). Prompt quality across models still needs wider trials.
