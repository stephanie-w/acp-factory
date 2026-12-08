Execute the `code-reviewer` skill against the workspace diff (`git diff <base>...HEAD`, using the base branch named in `## Task Context` or falling back to `origin/HEAD`). Do not modify any files:
1. Conduct a Two-Axis Review:
   - Axis 1 (Spec Fidelity): Verify every `AC-n` row and test falsifiability. If a Builder Implementation Summary is present in the context, treat its claimed tests and Before/After evidence as claims to verify against the diff.
   - Axis 2 (Craftsmanship & Code Smells): Audit against AGENTS.md and the Fowler Code Smell Baseline (flag Speculative Generality, Duplicated Code, Shotgun Surgery, etc. as `[major]`).
2. Output ONLY the structured report matching `skills/code-reviewer/templates/review-report.md`:
   - `### Risk Classification: <LOW | MEDIUM | HIGH>` followed by `- **Reason**: ...`
   - `### Acceptance Criteria Verification` table
   - `### Findings` (code quality/correctness findings or `- None.`)
   - End with `STATUS: <ACCEPTED | REVISION_NEEDED | NEEDS_HUMAN>`
3. Do NOT read `.factory/runs/`, `.factory/latest-*`, or prior stage transcripts — you do not have access to them. Treat the supplied GitHub Issue/PR context and workspace diff as your sole source of truth.
