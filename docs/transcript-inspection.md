# Exploring `transcript.summary.json` with `jq`

Each attempt in `<runs-dir>/<run-id>/attempt-<N>/` writes three transcript files. `<runs-dir>` is the resolved `runs_dir` (`FACTORY_RUNS_DIR` > `runs_dir` config > repo-scoped XDG data directory); `history`, `inspect`, and `stats` also read legacy `<workspace>/.factory/runs/` directories as a fallback.

- `transcript.summary.json` — compact structured summary (previews, tool calls, file operations, permissions, usage/duration).
- `transcript.json` — full raw ACP event/tool-call payload.
- `transcript.md` — human-readable Markdown log.

`transcript.summary.json` is designed for fast inspection with `jq`.

## Branched Run Layout

Branched stages (for example a multi-branch `review` with `prime` and reviewer
branches) write each session under a branch slug instead of the run root:

```text
<runs-dir>/<run-id>/run.json
<runs-dir>/<run-id>/prime/attempt-1/transcript.summary.json
<runs-dir>/<run-id>/code-reviewer/attempt-1/transcript.summary.json
<runs-dir>/<run-id>/security-auditor/attempt-1/transcript.summary.json
```

Branch slugs are the `dir` values recorded in `run.json["branches"]`, plus
`prime` for the parent session. `acp-factory inspect` and `acp-factory stats`
understand this layout; pass `--branch <slug>` to select one branch, or omit it
to default to `prime` when present (inspect) or aggregate every branch (stats).

`run.json` records skill adoption with three top-level keys: `skills` (stage
skills configured explicitly), `discovered_skills` (APM/workspace skills offered
on the first turn), and `used_skills` (offered skills whose `SKILL.md` appeared
in a tool call's input). Both skill lists are
sorted and deduplicated, and branched runs union them across `prime` and all
branches.

## Prompt-Check Transcript Layout

Prompt checks persist their own session transcripts under the attempt directory:

```text
<runs-dir>/<run-id>/attempt-1/check-2-code-review/transcript.summary.json
<runs-dir>/<run-id>/prime/attempt-1/check-1-prime-check/transcript.summary.json
```

Each `check-<k>-<slug>/` directory mirrors the attempt transcript files
(`transcript.json`, `transcript.summary.json`, `transcript.md`). `inspect`
accepts `--check <slug-or-index>` (a slug, 1-based index, or full directory name
such as `check-2-code-review`) to select one prompt check for the chosen attempt
and branch. `stats` folds readable prompt-check transcripts into single-attempt
and multi-run aggregates (`--check` is not a `stats` flag); explicit transcript
file targets are reported in isolation.

## Pick a File

Set a shell variable to the summary you want to inspect (for example, the newest run's first attempt):

```bash
# Set this to FACTORY_RUNS_DIR, the configured runs_dir, or a legacy .factory/runs.
RUNS_DIR="${FACTORY_RUNS_DIR:-.factory/runs}"
SUMMARY="$(ls -td "$RUNS_DIR"/20* 2>/dev/null | head -n 1)/attempt-1/transcript.summary.json"
```

## Top-Level Structure

```bash
jq 'keys' "$SUMMARY"
```

Fields:

- `summary`: `{duration_seconds, stop_reason, tool_call_count, file_operations_count, tokens, cost_usd}`
- `prompt_preview`, `thought_preview`, `response_preview`: truncated text previews
- `tool_calls[]`: `{id, name?, title, kind, status, raw_input, output_preview, raw_output}`
- `file_operations[]`: file edits/writes recorded by the tracker
- `permissions[]`: `{title, kind, outcome}`

### JSON Schema

Generated from `TurnSummary.to_condensed_dict()` in [`src/acp_factory/acp/events.py`](../src/acp_factory/acp/events.py):

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "TranscriptSummary",
  "type": "object",
  "required": [
    "summary",
    "prompt_preview",
    "response_preview",
    "thought_preview",
    "tool_calls",
    "file_operations",
    "permissions"
  ],
  "additionalProperties": false,
  "properties": {
    "summary": {
      "type": "object",
      "required": [
        "duration_seconds",
        "stop_reason",
        "tool_call_count",
        "file_operations_count",
        "tokens",
        "cost_usd"
      ],
      "additionalProperties": false,
      "properties": {
        "duration_seconds": { "type": "number" },
        "stop_reason": { "type": "string" },
        "tool_call_count": { "type": "integer" },
        "file_operations_count": { "type": "integer" },
        "tokens": { "type": "integer" },
        "cost_usd": { "type": "number" }
      }
    },
    "prompt_preview": { "type": "string" },
    "response_preview": { "type": "string" },
    "thought_preview": { "type": "string" },
    "tool_calls": {
      "type": "array",
      "items": {
        "type": "object",
        "required": ["id", "title", "kind", "status"],
        "additionalProperties": false,
        "properties": {
          "id": { "type": ["string", "null"] },
          "name": {
            "type": "string",
            "description": "Stable ACP tool name, present only when reported by the agent."
          },
          "title": { "type": "string" },
          "kind": { "type": "string" },
          "status": { "type": "string" },
          "raw_input": {},
          "output_preview": { "type": "string" },
          "raw_output": {}
        }
      }
    },
    "file_operations": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": { "type": ["string", "null"] }
      }
    },
    "permissions": {
      "type": "array",
      "items": {
        "type": "object",
        "additionalProperties": { "type": "string" },
        "properties": {
          "title": { "type": "string" },
          "kind": { "type": "string" },
          "outcome": { "type": "string" }
        }
      }
    }
  }
}
```

## Common `jq` Queries

### 1. Run Overview (Duration, Stop Reason, Counts, Usage)

```bash
jq '.summary' "$SUMMARY"
```

Include the truncated prompt and response previews:

```bash
jq '{summary, prompt_preview, response_preview}' "$SUMMARY"
```

### 2. List All Tool Calls in Order

```bash
jq -r '.tool_calls | to_entries[] | "\(.key)\t[\(.value.kind)/\(.value.status)]\t\(.value.name // "-")\t\(.value.title)"' "$SUMMARY"
```

### 3. Count Tool Calls by `kind` and `status`

```bash
jq '.tool_calls | group_by(.kind) | map({kind: .[0].kind, count: length})' "$SUMMARY"
```

```bash
jq '.tool_calls | group_by(.status) | map({status: .[0].status, count: length})' "$SUMMARY"
```

### 4. Find Failed or Non-Zero-Exit Tool Calls

```bash
jq '.tool_calls[] | select(.status != "completed" or (.raw_output.metadata.exit? // 0) != 0) | {id, title, kind, status, exit: .raw_output.metadata.exit?, output_preview}' "$SUMMARY"
```

### 5. Filter Tool Calls by Title or Kind

Only shell/command executions (`kind == "execute"`):

```bash
jq -r '.tool_calls[] | select(.kind == "execute") | "\(.status)\t\(.title)"' "$SUMMARY"
```

Search titles with a regex (case-insensitive):

```bash
jq '.tool_calls[] | select(.title | test("git|gh|pytest"; "i")) | {id, name, title, status, output_preview}' "$SUMMARY"
```

`name` is the stable ACP tool name and is absent on older transcripts. Filter on it
only when present:

```bash
jq '.tool_calls[] | select(.name? == "run_command") | {id, name, title, status}' "$SUMMARY"
```

`acp-factory inspect` shows `-` in the `Name` column and omits `name:` from the
`--call` detail panel when a transcript has no recorded name.

### 6. Inspect One Tool Call in Detail (by Index or `id`)

Using the index from query #2 (for example, index `0`):

```bash
jq '.tool_calls[0]' "$SUMMARY"
```

Print only its `output_preview` as raw text:

```bash
jq -r '.tool_calls[0].output_preview' "$SUMMARY"
```

### 7. Inspect File Operations & Permissions

```bash
jq '.file_operations' "$SUMMARY"
```

```bash
jq '.permissions | group_by(.outcome) | map({outcome: .[0].outcome, count: length, titles: (map(.title) | unique)})' "$SUMMARY"
```

List any denied permissions:

```bash
jq '.permissions[] | select(.outcome != "approved")' "$SUMMARY"
```

### 8. Compare Across All Attempts in a Run

```bash
RUN_DIR="$(ls -td "$RUNS_DIR"/20* | head -n 1)"
jq -s 'to_entries[] | {attempt: (.key + 1), summary: .value.summary}' "$RUN_DIR"/attempt-*/transcript.summary.json
```

---

## Reproducible Before/After (A/B) Token & Performance Comparisons

When evaluating prompt changes, CLI environment flags, tool shims, or model swaps, use the built-in `history`, `stats`, and `inspect` commands alongside `jq` to compare runs on the same stage (or same issue via `--dry-run`).

### 1. Identify Candidate Run IDs

List recent runs in chronological order (`acp-factory history` sorts newest-first across the resolved `runs_dir` and any legacy `<workspace>/.factory/runs/` entries):

```bash
uv run acp-factory history --limit 15
```

Or filter runs for a specific stage (e.g., `triage`, `spec`, `build`, `review`) directly from the resolved `runs_dir`:

```bash
for d in $(ls -td "$RUNS_DIR"/20* | head -n 15); do
  jq -c '{run_id, stage, issue_id, model, succeeded, attempts_used, duration_seconds, tokens: .usage.total_tokens}' "$d/run.json"
done
```

### 2. Controlled Same-Issue A/B Testing with `--dry-run`

To compare two configurations, prompts, or models on the **exact same GitHub Issue and stage** without mutating GitHub labels or posting comments:

1. **Run Baseline (A)** in `--dry-run` mode (or on a specific model via `--model`):
   ```bash
   uv run acp-factory issue <ISSUE_ID> --stage triage --dry-run
   ```
   *(Note: `--dry-run` writes its proposed Issue/PR bodies to `<runs-dir>/dry-run/`. Full run directories under `<runs-dir>/<timestamp>-<id>/` are written by every execution, including dry runs; copy `<runs-dir>/<run-id>` before re-running if you want to preserve it.)*
2. **Apply Optimization / Switch Model (B)** and run the same stage again.

### 3. Compare Token Breakdown & Tool Output Volume (`acp-factory stats`)

Run `acp-factory stats <run-id>` on the Before (`RUN_A`) and After (`RUN_B`) run IDs:

```bash
for r in <RUN_A> <RUN_B>; do
  echo "=== $r ==="
  uv run acp-factory stats "$r"
done
```

When the target is a branched run, `acp-factory stats <run-id>` aggregates
`prime` and every declared branch, adds a `Stats by Branch` table, and tags
slowest/largest call rows with their branch. Use `--branch <slug>` for a single
branch and `--attempt <n>` to restrict the aggregate to one attempt. Persisted
prompt-check transcripts under `attempt-<N>/check-<k>-<slug>/` are folded into
single-attempt and branched/multi-run stats; single-run output notes the count
with `(+N prompt check(s))`.

Across multiple runs (`acp-factory stats --limit N`), `used_skills` and
`discovered_skills` drive a `Skill Usage` table showing `Used / Offered` and a
percentage rate per skill; `--json` exposes the same rows under `"skills"`.
Runs whose `run.json` predates these fields are skipped in the adoption
denominator.

```bash
# Aggregate every branch and attempt
uv run acp-factory stats <BRANCHED_RUN_ID>
uv run acp-factory stats <BRANCHED_RUN_ID> --json

# Single branch, or one attempt across branches
uv run acp-factory stats <BRANCHED_RUN_ID> --branch code-reviewer
uv run acp-factory stats <BRANCHED_RUN_ID> --attempt 2
```

Even when an ACP agent does not emit provider-level `usage_update` token telemetry (`Tokens: 0`), `acp-factory stats` computes a deterministic character-based token estimate (`~4 chars/token`) split across four buckets:

| Bucket | What It Measures | Which Optimizations Affect It |
| :--- | :--- | :--- |
| **`prompt`** | Initial task + persona + stage instructions | Lazy skill/template attachment ([#50](https://github.com/stephanie-w/acp-factory/issues/50)), concise prompt headers |
| **`thought`** | Intermediate agent reasoning & tool-loop narration | Scoped caveman / quiet tool-loop directives ([#53](https://github.com/stephanie-w/acp-factory/issues/53)), `thought_max_chars` |
| **`response`** | Final assistant stage report / verdict text | Terse final response rules ([#53](https://github.com/stephanie-w/acp-factory/issues/53)) |
| **`tool output`** | Cumulative characters returned by `read`, `execute`, etc. | Low-noise CLI env & `RIPGREP_CONFIG_PATH` ([#49](https://github.com/stephanie-w/acp-factory/issues/49)), noisy-path guardrails ([#51](https://github.com/stephanie-w/acp-factory/issues/51)), `PATH` tool shims ([#52](https://github.com/stephanie-w/acp-factory/issues/52)) |

### 4. Side-by-Side JSON Comparison with `jq`

To compare exact character and estimated-token metrics between two or more runs in a single table using `acp-factory stats <run-id> --json`:

```bash
for r in <RUN_A> <RUN_B>; do
  uv run acp-factory stats "$r" --json | jq '{
    transcript: (.transcript | split("/")[-3]),
    duration_s: .duration_seconds,
    tool_calls: .tool_call_count,
    failed_calls: .failed_count,
    tool_output_chars: .total_output_chars,
    est_tokens_total: .estimated_tokens,
    breakdown: .estimated_tokens_breakdown
  }'
done
```

### 5. Drill Into the Heaviest Tool Calls (`acp-factory inspect`)

When a run has high `tool_output` or `thought` tokens, use `acp-factory inspect` to pinpoint the exact cause:

```bash
# List all tool calls with kind, status, exit code, and duration
uv run acp-factory inspect <RUN_ID>

# Filter only shell executions or failed calls
uv run acp-factory inspect <RUN_ID> --kind execute
uv run acp-factory inspect <RUN_ID> --failed

# Inspect the full input and output of a specific tool call (e.g. #7 from Top 10 Largest Outputs)
uv run acp-factory inspect <RUN_ID> --call 7

# Inspect intermediate thoughts/narration or final response
uv run acp-factory inspect <RUN_ID> --thoughts
uv run acp-factory inspect <RUN_ID> --response
```

For a branched run, select one branch with `--branch`/`-b`. Omitting `--branch`
defaults to `prime` when it has the requested attempt; a branches-only run exits
`1` and lists the available slugs.

```bash
# Inspect a reviewer branch
uv run acp-factory inspect <BRANCHED_RUN_ID> --branch security-auditor

# Defaults to prime/attempt-1
uv run acp-factory inspect <BRANCHED_RUN_ID>
```

To drill into a persisted prompt check within the selected attempt, add
`--check <slug-or-index>` (slug, 1-based index, or full `check-<k>-<slug>`
directory name). Invalid or missing selectors exit `1` and list the available
prompt checks; `--check` cannot be combined with an explicit transcript file.

```bash
# Inspect a prompt check by slug or 1-based index
uv run acp-factory inspect <RUN_ID> --check code-review --response
uv run acp-factory inspect <BRANCHED_RUN_ID> --branch security-auditor --check 1 --calls
```

Add `--raw` to print the exact selected text to stdout with no `Transcript:` header
and no Rich `Panel` borders, which is convenient for copy/paste or piping:

```bash
# Copy a raw Markdown report to the clipboard
uv run acp-factory inspect <RUN_ID> --response --raw | wl-copy

# Raw thoughts, raw response, or a single tool call's output
uv run acp-factory inspect <RUN_ID> --thoughts --raw
uv run acp-factory inspect <RUN_ID> --response --raw
uv run acp-factory inspect <RUN_ID> --call 7 --raw
```

Without `--raw`, panel borders are omitted automatically when stdout is not a TTY,
so `uv run acp-factory inspect <RUN_ID> --response | cat` already prints unboxed
text (while keeping the `Transcript:` header). Interactive terminals keep the
boxed panels unless `--raw` is passed. `--json` takes precedence over `--raw`.

