Perform a short, read-only priming turn before the review branches fork. Do not modify any files:
1. Inspect the workspace diff with `git diff "$FACTORY_BASE_REF"...HEAD` using the `Base Ref` supplied in `## Task Context` (the `FACTORY_BASE_REF` environment variable always carries the resolved ref).
2. Read the touched files as needed to understand the change.
3. Output a brief factual summary of the changed files and the scope of the diff.

Do NOT emit a review or security verdict, and do NOT read `.factory/runs/`, `.factory/latest-*`, or prior stage transcripts — you do not have access to them. Treat the supplied GitHub Issue/PR context and workspace diff as your sole source of truth.
