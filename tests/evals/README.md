# Autonomy classifier eval

`autonomy.jsonl` holds 66 hand-labeled examples: `{id, text, is_autonomy, tags}`.

- The first 20 (13 positives, 7 negatives) are descriptions alone, with real
  text from USAspending (2026-11-09 snapshot) and a recorded DoD contract
  announcement page.
- The other 46 (15 positives, 31 negatives), added 2026-12-24, are whole texts
  as the classifier now reads them: recipient, the contract an order was placed
  under, product code and industry, then the description. The positives say
  nothing by themselves ("CPU HARDWARE", "LAST TIME BUY") and are settled by
  their context; the negatives are where context misleads: computers and engine
  parts filed under the "UNMANNED AIRCRAFT" code, a base-operations contract
  called "UABOS", and a drone maker's materials research. They were labeled by
  reading, not checked against the contracts themselves.
- The first negatives are deliberately hard too. They're real keyword false positives:
  urinalysis "UA" supplies and "UAC" (unauthorized commitment) ratifications
  that matched the `UAS` keyword, a satellite program named "SWARM", and a
  laptop order filed under the "UNMANNED AIRCRAFT" PSC code. There are also
  two long-form announcement paragraphs with no autonomy content.
- `id` is `<source>:<source_id>`, so you can trace each example back to its origin.

Run it (live LLM calls; needs the API key of the model's provider):

    uv run --env-file .env python -m pipeline.extract.eval_classifier
    uv run --env-file .env python -m pipeline.extract.eval_classifier --model gemini:gemini-3.8-flash

Without `--model` it uses `EXTRACT_MODEL`. It also prints the tokens used and
their estimated cost at the prices in `config/pricing.yaml`.

It reports precision/recall/F1 for `is_autonomy`, micro-averaged and per-tag
P/R over tags, and lists every miss. This is a smoke test, not a benchmark. Grow the
set whenever a misclassification turns up in production
data.
