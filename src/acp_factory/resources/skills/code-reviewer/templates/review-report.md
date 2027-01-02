### Risk Classification: <LOW | MEDIUM | HIGH>
- **Reason**: <one sentence naming the touched files/behaviors and any path rule triggered>

### Acceptance Criteria Verification
| ID | Status | Evidence (`file:line` or test/check) |
| :--- | :--- | :--- |
| AC-1 | PASS / FAIL | `<repo-relative file:line and test name>` |

### Findings
1. `[blocking|major|minor]` `[unambiguous|needs_human]` `path/to/file.ext:123`
   - **Problem**: <factual description of the defect>
   - **Impact**: <what breaks or goes wrong>
   - **Fix**: <concrete action to resolve>
*(Write `- None.` if no findings.)*

### Resolved Findings
*(Optional, delta review rounds only. Log prior findings verified fixed, e.g. `- [major] path/to/file.ext:123 resolved by <evidence>`. Omit if none.)*

STATUS: <ACCEPTED | REVISION_NEEDED | NEEDS_HUMAN>
