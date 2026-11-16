# WORKFLOW RULES — Botify AI Repository (OpenCode Default Operating Procedure)

# Date
Established: 2026-09-26

# Repository / project path
`/home/Kamsi/projects/AI-Business-Platform/AI-Business-Platform-main`

Project: Botify AI (Python / Flask backend, PostgreSQL-backed, WhatsApp + AI agent platform)
Report directory (canonical location for all reports): `OPENCODE_REPORTS/`

Note on VCS state at time of writing: the working directory is **not** a git repository
(`git status` returns `fatal: not a git repository`). Git safety rules below still apply
in full and become active the moment version control is initialized or a nested repo is entered.

# Scope
This document defines the mandatory default workflow for all OpenCode sessions operating on this
repository. It covers reporting, evidence standards, read-only conduct, test reporting, and git
safety. It applies to every task type: audits, investigations, analyses, verifications, reviews,
implementations, and test runs.

These rules are project-level defaults. They are overridden only by an explicit, direct
instruction from the repository owner.

# Objective
Establish a repeatable, evidence-based, non-destructive engineering process in which:
1. No conclusion is ever trusted without traced evidence.
2. No work is lost because it only existed in a chat buffer.
3. History of findings is preserved and comparable over time.
4. No production code is changed without explicit authorization.
5. Every claim about test results or fixed defects is verifiable.

# Methodology
The rules below are adopted verbatim from the project owner's directive, organized into the
required report structure, and extended with concrete enforcement notes and examples so they are
unambiguous in practice.

---

## 1. REPORTS MUST ALWAYS BE SAVED TO FILES

Whenever a task produces an audit, investigation, analysis, verification, review, implementation
report, test report, or findings report:

- Write the **complete** report to a Markdown file inside `OPENCODE_REPORTS/`.
- Create the directory if it does not exist.
- Use a clear, descriptive, uppercase-snake-case filename.

Examples of accepted filenames:
- `OPENCODE_REPORTS/AI_AGENT_BASELINE_AUDIT.md`
- `OPENCODE_REPORTS/CRITICAL_FINDINGS_VERIFICATION.md`
- `OPENCODE_REPORTS/R2_IMPLEMENTATION_REPORT.md`

Enforcement notes:
- The OpenCode chat/TUI is **never** the only location for a report.
- The Markdown file is the **authoritative, complete** report. Chat output is a summary only.
- After writing the file, respond in chat with only a concise summary.
- A task is not "done" until the report file exists on disk.

## 2. NEVER OVERWRITE PREVIOUS REPORTS

- Do not overwrite an existing report unless the owner explicitly instructs it.
- Create a **new** report file for each distinct task or investigation.
- Preserve previous reports so results can be compared, diffed, and audited later.

Enforcement notes:
- If a filename already exists, choose a more specific name (e.g. suffix with a date,
  round identifier, or scope) rather than replacing content.
- Pre-existing reports currently living at the repository root
  (`OPENCODE_REPORT.md`, `OPENCODE_CRITICAL_VERIFICATION.md`) are **historical artifacts** and must
  not be modified, moved, or deleted. Any migration into `OPENCODE_REPORTS/` requires explicit
  owner approval and must preserve the original.

## 3. REPORT STRUCTURE

Every report should contain, where applicable, the following sections in this order:

```
# Title
# Date
# Repository / project path
# Scope
# Objective
# Methodology
# Findings
# Evidence
# Severity
# Production impact
# Tests performed
# Results
# Confirmed issues
# Uncertain issues
# Architectural concerns
# Existing strengths
# Recommended next steps
# Files affected
# Verification
# Final status
```

Enforcement notes:
- Omit a section only when it is genuinely inapplicable, and say why it was omitted.
- Never leave a section as an empty stub; write "None identified" or "Not applicable" instead.
- Findings must be traceable to the section that reports them (Findings / Confirmed issues /
  Uncertain issues / Architectural concerns).

## 4. EVIDENCE STANDARD

- Inspect the actual code and trace real call paths. Do not reason from filenames or assumptions.
- Give exact file paths and line numbers whenever possible (e.g. `backend/app.py:1234`).
- Clearly distinguish confirmed defects from architectural concerns and from speculation.
- Do not invent, guess, or infer missing evidence.
- State explicitly when something **could not be verified**, and why (missing access, missing
  dependency, external service, no test coverage, etc.).

Enforcement notes:
- A claim without a `path:line` citation, a command's output, or an explicit "unverified" label
  is not acceptable evidence.
- Absence of evidence must be reported as such, not filled in by assumption.

## 5. READ-ONLY BY DEFAULT

For audits, investigations, reviews, and verification tasks:

- **DO NOT** modify source code, tests, configuration, database files, or dependencies
  unless implementation is explicitly authorized.
- Inspect and report first. Verify second. Implement only approved fixes third.

Enforcement notes:
- Default stance is read-only. Writing a report file inside `OPENCODE_REPORTS/` is the only
  permitted write during an audit/investigation unless authorized otherwise.
- Running tests is permitted; modifying them is not.
- Any change to `backend/`, `requirements.txt`, database files, or config requires an explicit
  go-ahead from the owner.

## 6. TEST REPORTING

- Record every test command executed, verbatim.
- Record the exact result of each command (pass/fail counts, exit code, error output).
- Record failures introduced by the change **separately** from pre-existing failures.
- Never claim a test passed unless it was actually run in this session and observed.
- Never claim a defect is fixed unless the relevant regression test actually passes.

Enforcement notes:
- If a test could not be run, say so explicitly and state the blocker.
- "Tests not run" is an acceptable report entry; a false "tests pass" is not.
- Identify the runner actually used (e.g. `pytest`, `.venv/bin/python -m pytest`) and its version
  context, since multiple environments may exist in this project.

## 7. GIT SAFETY

- Do **not** commit, push, merge, rebase, cherry-pick, stash, reset, clean, or rewrite history
  unless explicitly requested.
- Never use these commands:
  - `git add -A`
  - `git add .`
  - `git commit -a`
  - `git reset --hard`
  - `git clean -fd`
- Inspect `git status` before making any repository changes.

Enforcement notes:
- Stage files explicitly by path only.
- `git status` output must be inspected and reported before any staged change.
- Branch creation is permitted only on request; pushing is never implicit.
- Current state reminder: this directory is not yet a git repository, so no history exists to
  protect — initialize version control only with owner approval.

## 8. CHAT OUTPUT

Do not dump large reports into the OpenCode interface. Provide exactly:

1. The report filename.
2. A concise summary.
3. Key findings.
4. Tests performed and results.
5. The recommended next action.

Enforcement notes:
- Full detail, evidence tables, and long code excerpts belong in the Markdown file.
- Chat summaries must never contradict the report file; the file is the source of truth.

## 9. IMPORTANT WORKFLOW ORDER

Always follow this order unless the owner explicitly says otherwise:

```
INSPECT → VERIFY → REPORT → GET APPROVAL → IMPLEMENT → TEST → REPORT AGAIN
```

Enforcement notes:
- IMPLEMENT is gated on an explicit approval. "Fix it" style approval must be given per task.
- After implementation, a **second** report is mandatory (implementation + test results), and it
  must be a new file per rule 2 (e.g. `R2_IMPLEMENTATION_REPORT.md`).
- Verification precedes reporting so that the report reflects traced reality, not first impressions.

## 10. FINAL RULE

The Markdown report is the source of truth. If the report is too large for the OpenCode
interface, that is acceptable and expected. Save the entire report to the file and summarize it in
chat only.

---

# Findings

This document is a process definition; it introduces no code defects. Operational findings
relevant to its immediate application:

| # | Finding | Severity | Status |
|---|---------|----------|--------|
| F-1 | `OPENCODE_REPORTS/` did not exist prior to this document and was created empty | Info | Resolved |
| F-2 | Two prior reports exist at repository root (`OPENCODE_REPORT.md`, `OPENCODE_CRITICAL_VERIFICATION.md`) and are **not** in the canonical `OPENCODE_REPORTS/` location | Low | Deferred — migration requires owner approval; originals left untouched |
| F-3 | Working directory is not a git repository, so rule 7 (git safety) has no history to protect yet | Info | Open — informational; initialization requires owner approval |
| F-4 | A `.pytest_cache/` and `__pycache__/` directories are present, indicating prior test execution outside this session | Info | Noted only; not attributed to this session |

# Evidence
- `ls -la` at repository root: no `OPENCODE_REPORTS/` present before creation; root report files
  `OPENCODE_REPORT.md` (77,456 bytes) and `OPENCODE_CRITICAL_VERIFICATION.md` (22,996 bytes) present.
- `git status` → `fatal: not a git repository (or any of the parent directories): .git`
  (run twice: once alone, once with `git log --oneline -5`).
- `ls -la backend` → 24 entries including `app.py` (181,775 bytes), `conftest.py`,
  `migrate_to_postgres.py`, `run_production_migrations.py`, `seed_demo.py`, `upgrade_payment_schema.py`,
  `upgrade_whatsapp_message_schema.py`, and 7 `test_*.py` files.
- `find backend -maxdepth 2 -type d` → `database/`, `models/`, `services/{ai,integrations,payments}`,
  `static/{css,images}`, `templates/`, `voice_models/piper`.
- Directory creation confirmed via `ls -la OPENCODE_REPORTS` (empty prior to this file being written).

# Severity
No production defects were assessed in this task. Finding severities above are process-level only:
F-1 Info, F-2 Low, F-3 Info, F-4 Info.

# Production impact
None. No production code, configuration, tests, dependencies, or database files were created,
modified, moved, or deleted. The only filesystem change in this task is the creation of the
directory `OPENCODE_REPORTS/` and the single new file
`OPENCODE_REPORTS/WORKFLOW_RULES.md`.

# Tests performed
None. This task is a documentation/process task and modifies no executable code. No test command
was run, and no test result is claimed.

# Results
N/A — see "Tests performed".

# Confirmed issues
- F-2: Prior reports reside outside the newly designated canonical report directory.
- F-3: Repository is not under version control at the project root.

# Uncertain issues
- Whether the root-level `OPENCODE_REPORT.md` / `OPENCODE_CRITICAL_VERIFICATION.md` should be moved,
  copied, or left permanently in place. Not decided; requires owner input.
- Whether a git repository exists at a parent directory or in a sibling checkout of this project.
  Only the project root was probed.

# Architectural concerns
- Process risk: reports generated before this workflow existed (F-2) are outside the canonical
  location, creating a split source of truth until reconciled.
- Process risk: without version control (F-3), rule 7 protects nothing and there is no history to
  diff future fixes against, which weakens the "compare reports later" guarantee in rule 2.
- Test-suite hygiene (observed, not modified): 7 `test_*.py` files sit at `backend/` top level
  alongside a 181 KB single-module `app.py`, indicating a large monolithic surface. Recorded here
  only as context for future audits.

# Existing strengths
- Clear module separation under `backend/services/` (`ai`, `integrations`, `payments`).
- A dedicated migration path already exists (`migrate_to_postgres.py`, `run_production_migrations.py`,
  `upgrade_payment_schema.py`, `upgrade_whatsapp_message_schema.py`) plus `conftest.py`, indicating
  existing test and database-discipline intent worth preserving.
- Prior high-quality reports already exist and show evidence-based practice; they are preserved.

# Recommended next steps
1. Approve this workflow as the project default (no code change required to activate).
2. Decide the disposition of the two root-level reports: leave in place, or copy into
   `OPENCODE_REPORTS/` as archived originals (copy is the safe, non-destructive option).
3. Decide whether to initialize git at the project root so rule 7 becomes enforceable; if yes, an
   initial explicit-path commit should be authorized separately.
4. Use the next real task to validate the workflow end-to-end and produce the first canonical
   report at `OPENCODE_REPORTS/<TASK_NAME>.md`.

# Files affected
Created:
- `OPENCODE_REPORTS/WORKFLOW_RULES.md` (this file)

Created (directory only):
- `OPENCODE_REPORTS/`

Modified: none
Deleted: none
Moved: none

# Verification
- `ls -la OPENCODE_REPORTS` confirms the directory exists and contains `WORKFLOW_RULES.md`.
- No file outside `OPENCODE_REPORTS/` was touched; root report files retain their original
  timestamps and sizes.
- All ten workflow rules from the owner directive are present and traceable in this document
  (Rules 1–10, "Enforcement notes" subsections).

# Final status
COMPLETE — Workflow established as the default operating procedure for this repository.
No production code was modified.
