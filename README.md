<p align="center">
  <img src="assets/gander.svg" width="120" alt="Gander logo: a lowercase g drawn as a goose"/>
</p>

<p align="center"><em>a closer look at any CV</em></p>

**Live app:** https://gander-production-2e9d251d.up.railway.app

Local run:

```bash
uv sync && OPENROUTER_API_KEY=... uv run python app.py
```

The PDF/DOCX fixtures use Git LFS. Install it and run `git lfs install` before
cloning, or run `git lfs pull` in an existing clone.

Fresh-clone check:

```bash
git clone https://github.com/fridrichmrtn/probable-goose-machine gander
cd gander
uv sync
OPENROUTER_API_KEY=... uv run python app.py
```

Docker (no local Python toolchain needed):

```bash
docker build -t gander .
docker run -e OPENROUTER_API_KEY=... -p 7860:7860 gander
```

Then open http://localhost:7860. The container fails fast with a clear message
if `OPENROUTER_API_KEY` is unset (`gander.llm.check_env()` runs at startup).

Open the printed local Gradio URL, upload `tests/fixtures/cvs/03_ds_horak.pdf`
or another PDF/DOCX CV, and wait for the final report. A healthy run has a
non-empty score (`score.total > 0`) and either populated Salary, Confidence,
and Plan sections or clear inline `StageFailure` copy when a live dependency
does not have enough evidence.

## What It Does

Gander accepts a PDF or DOCX CV and returns a seniority report with four blocks:
score, salary range, confidence, and a growth plan. It is built around one rule:
every CV-derived claim must be grounded in a literal quote from the CV.

```
Upload
  -> ingest/redact/profile
  -> score + salary
  -> confidence + growth
  -> report
```

- **Profile** extracts skills, experience, education, soft signals, role,
  country, location, and tenure from the redacted CV.
- **Score** computes a weighted 0-100 score across skills, experience,
  education, and soft signals.
- **Salary** searches live market snippets and asks an LLM to produce a
  source-grounded range.
- **Confidence** judges the salary evidence independently and caps the tier
  when CV parsing was thin.
- **Plan** suggests 3-5 grounded next actions, each tied back to verified CV
  evidence without asking the candidate to redo old work.

### Grounding

Substring verification is the main reliability choice. The extractor and
scorer can only keep an item if its anchor quote appears in the redacted CV.
The verifier also supports section-local matching, so an education quote
cannot accidentally validate against a skills line. See `src/gander/verify.py`.

### Confidence Isolation

The confidence stage does not read the salary estimator's reasoning. It
recomputes an evidence tier from the sources, then deterministic code applies
CV-quality caps when role, location, or score components are weak. See
`src/gander/confidence.py`.

### Observability

Every stage emits structured events for duration, provider usage, token cost
where available, and failure reasons. The report's "Limits and run details" row
shows total latency and cost for the run. See `src/gander/obs.py` and
`src/gander/pipeline.py`.

## Decisions

I started with MiniMax because the project brief rewards practical AI-first
judgment, not defaulting to the most familiar frontier provider. The T05 spike
validated the core jobs on `MiniMax-M2.7-highspeed`: 100% anchor verification
on the junior and senior fixtures, scores of 22 and 87, and average latencies
of 14.9s and 18.3s. Later work moved the runtime to OpenRouter/Gemini so the
same pipeline can run Gemini/Claude-family model slugs without per-provider
SDK branches.

The `ddgs` package is deliberately used instead of a paid search API. It keeps the
reviewer setup at zero accounts beyond the LLM key, and it makes the salary
stage easy to run locally. The cost is real: search engines can rate-limit or return thin
results. The salary stage fails closed when fewer than two usable sources
survive, and T37 tracks deterministic DDG cassettes for the live suite.

Gradio was chosen for speed and reviewability. It started on Hugging Face Spaces
and now runs on Railway, which does not put it to sleep between visits. The app
is one public URL, one upload control, and no account system. That constraint
kept the product honest: no persistence, no user database, no hidden batch
queue, and no state that would complicate the privacy story.

PII redaction is regex-first rather than LLM-first. Names, emails, phone
numbers, URLs, postal codes, and date-like values are removed before scoring.
This avoids adding another model failure mode at the privacy boundary. It does
not remove every possible demographic or prestige signal, so the report copy
frames outputs as reviewer hypotheses, not authoritative judgments.

The biggest cuts are intentional: no dedicated OCR engine, no auth, no
persistence, no batch mode, no LLM PII pass, and no claim of fairness
validation across protected groups. PDF vision handles scanned pages; the
pipeline fails loudly when vision and local text fallback both lack evidence.

## Providers

Gander uses OpenRouter by default:

```bash
export OPENROUTER_API_KEY=...
uv run python app.py
```

OpenRouter model slugs may point at Anthropic, Gemini, OpenAI, or other hosted
models, but Gander does not use the direct Anthropic SDK/provider path.

A second, non-paid provider value `local` targets a self-hosted,
OpenAI-compatible endpoint (Ollama by default). It is OFF by default — OpenRouter
stays primary for every slot. Opt in two ways, which layer:

```bash
# Global: route every text slot (reasoning + cheap + extract) to local at once.
export GANDER_LLM_PROVIDER=local
export GANDER_LOCAL_BASE_URL=http://localhost:11434/v1   # default
export GANDER_LOCAL_API_KEY=local                         # default; Ollama ignores it
uv run python app.py

# Or per slot — a per-slot value overrides the global for that slot only.
OPENROUTER_API_KEY=... GANDER_LLM_PROVIDER_CHEAP=local uv run python app.py
```

Each local slot resolves its model from the matching `OPENROUTER_MODEL_<SLOT>`
override or a built-in Ollama default; pull those models on your box first.
Vision always uses OpenRouter (local models often lack a vision head), so even
under a global `GANDER_LLM_PROVIDER=local` — or an explicit
`GANDER_LLM_PROVIDER_VISION=local` — vision intentionally degrades back to
OpenRouter rather than failing. Self-hosted inference is free, so local calls
estimate to ~0 cost in telemetry.

When every text slot is `local`, no `OPENROUTER_API_KEY` is required and Gander
boots fully self-hosted. One caveat: a PDF still goes through vision ingest by
default, which needs the key — set `GANDER_PDF_INGEST_MODE=text` (deterministic
local extraction, below) to run PDFs keyless too.

By default, OpenRouter receives redacted CV text from both PDF and DOCX uploads
for analysis. PDF pages are rendered to images and uploaded unredacted to
OpenRouter for transcription. DOCX files use deterministic local text
extraction unless `GANDER_DOCX_INGEST_MODE=llm` is set. Setting
`GANDER_DOCX_INGEST_MODE=llm` also uploads unredacted DOCX text to the
configured LLM provider. OpenRouter calls go only to hosts on its zero data
retention list. Google, which serves Gemini, is on that list but may keep
prompts it flags for abuse. Salary searches send the detected role and market
to web search engines via `ddgs` (Brave, DuckDuckGo, Yahoo and Mojeek by
default). Queries may also include the detected city.
Uploaded files are deleted from the server within an hour.

To avoid PDF vision upload and use deterministic local PDF text extraction
instead:

```bash
GANDER_PDF_INGEST_MODE=text uv run python app.py
```

`GANDER_INGEST_MODE` remains as a legacy fallback when file-specific modes are
unset. Private real-CV live testing is opt-in only.

PDF vision is also bounded server-side by `GANDER_VISION_MAX_PDF_BYTES`,
`GANDER_VISION_MAX_PAGES`, rendered-page pixel limits, and total rendered image
bytes so large files cannot silently expand provider cost.

## Deployment

The app runs on Railway: project `gander`, service `gander`, built from the
`Dockerfile`. GitHub `main` is the source of truth. The service is connected to
this repository and waits for CI, so only commits that pass CI deploy automatically.

Service settings:

- Variable `OPENROUTER_API_KEY`: the app exits at startup without it.
- Variable `PORT=7860`: the port Gradio listens on and Railway probes.
- Variable `GRADIO_ANALYTICS_ENABLED=False`.
- Healthcheck path `/config`, one replica in EU West.

GitHub needs the `OPENROUTER_API_KEY` secret for the `openrouter-live` CI job.

To deploy the working tree without GitHub:

```bash
railway link --project gander --service gander
railway up
```

## Evaluation

Deterministic coverage is the normal local gate:

```bash
uv run pytest -m "not live and not e2e" -q
uv run ruff format --check .
uv run ruff check .
uv run mypy src/
```

Live tests are marked `live` and require provider keys plus network:

```bash
GANDER_LLM_PROVIDER=openrouter OPENROUTER_API_KEY=... uv run pytest -m live -v
```

Browser end-to-end tests are marked `e2e` and run locally only (not in CI). They
launch the Gradio app in-process with the LLM pipeline stubbed — no API keys, no
network — and drive it with Chromium via Playwright:

```bash
uv sync && uv run playwright install chromium && uv run pytest -m e2e
```

Corpus regeneration:

```bash
GANDER_LLM_PROVIDER=openrouter OPENROUTER_API_KEY=... uv run python scripts/eval_corpus.py --output-dir reports/repro --allow-provider-upload
```

Corpus regeneration sends the committed fixture CV contents to the configured
LLM provider. Run it only when that provider upload is acceptable for the
fixtures in scope.

Opt-in arbitrary-CV smoke:

```bash
GANDER_SMOKE_CV=/absolute/path/to/cv.pdf GANDER_LLM_PROVIDER=openrouter OPENROUTER_API_KEY=... uv run pytest tests/test_arbitrary_cv_smoke.py -m live -q
```

Current checked-in live corpus numbers are still pending an explicitly approved
fresh provider-upload run; see `reports/SUMMARY.md`. Scoring, salary and growth
run on DeepSeek Flash with Mistral Flash as the fallback; the other steps run
on Gemini Flash-Lite with DeepSeek Flash as the fallback. The earlier spike
that motivated the OpenRouter move measured Gemini Flash at 1.4s p50 for the
four-call extract/score probe, with $0.0043 provider-reported cost for those
four calls. MiniMax M2.7-highspeed was slower on the same probe, around 16.6s
p50, but had strong anchor survival.

## Bias And Limits

Gander removes obvious identity and contact fields before scoring, but it
cannot erase every bias channel. Employer names, language patterns, country,
and school names can still leak socioeconomic or prestige signals. The school
prestige smoke test compares the same research CV with and without the MFF UK /
Charles University header and records the score delta; the live number is
captured by `tests/test_bias_smoke.py` / `scripts/run_bias_smoke.py` when keys
are available and provider upload of the paired fixtures has been approved.

Known limitations:

- English and Czech CV shapes have the most coverage; other languages are best
  effort.
- Scanned PDFs require the default provider-vision path; text-only mode rejects
  them when no selectable text is available.
- Salary quality depends on live search availability.
- Non-CZ market salary support is country-aware, but not yet locally tuned per
  labor market.
- Fairness across protected groups has not been validated.

## Reviewer Cheat Sheet

- **Grounded claims:** `src/gander/verify.py` rejects unverified anchors.
- **Separate confidence:** `src/gander/confidence.py` recomputes evidence
  quality and applies CV-quality caps.
- **Observable pipeline:** `src/gander/obs.py` and `src/gander/pipeline.py`
  emit per-stage cost, latency, and failure signals.
- **Graceful failure:** `StageFailure` blocks render inline without hiding the
  rest of the report.
