Execute the `spec-writer` skill for the supplied ticket, triage notes (the `## Triage Report` in the Issue Body), and human comments, following the attached `# Active Skills` skill as the source of truth for procedure and output format.

If an existing specification is present in the factory block, operate in Incremental Revision Mode.

Do NOT read `.factory/runs/`, `.factory/latest-*`, or prior stage transcripts — you do not have access to them. Treat the supplied GitHub Issue context and codebase as your sole source of truth.
