Audit the workspace diff (`git diff "$FACTORY_BASE_REF"...HEAD`, using the `Base Ref` supplied in `## Task Context` when present) for security issues, following the inline `security-auditor` instructions under `# Active Skills` as the source of truth for audit procedure and output format. Do not modify any files.

Do NOT read `.factory/runs/`, `.factory/latest-*`, or prior stage transcripts — you do not have access to them. Treat the supplied GitHub Issue/PR context and workspace diff as your sole source of truth.
