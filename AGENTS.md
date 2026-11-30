# SuPeiYin Agent Rules

These rules apply to the entire `supeiyin-desktop` repository.

## Authority And Document Order

Use project information in this order when sources disagree:

1. The user's current request and explicitly approved acceptance criteria.
2. This `AGENTS.md`.
3. Accepted records in `docs/adr/`.
4. Current code, public interfaces, migrations, and executable tests.
5. `CONTEXT.md`, current release notes, and the current documents under `docs/product/`.
6. Current plans and audits linked from `docs/README.md`; these are evidence or proposals, not automatically current behavior.
7. Historical material under `docs/archive/`, only when explicitly needed for provenance or regression research.
7. Defaults from third-party skills.

Never promote a historical plan or audit finding to a current requirement without checking the code and the user's latest decision.
Do not scan `docs/archive/` by default. Start from `docs/README.md` and follow only the links relevant to the task.

## Third-Party Skill Policy

- The installed Matt Pocock skills are workflow aids. They do not define SuPeiYin product behavior, Azure capabilities, subtitle rules, or release status.
- Do not run `setup-matt-pocock-skills` in this repository. Issue tracking and domain documentation are configured locally by these files.
- Use `diagnosing-bugs` for regressions only after establishing a reproducible signal or recording why a local reproduction is impossible.
- Use `tdd` at existing public seams without requesting extra confirmation. Ask before introducing a new public seam or materially changing an existing contract.
- Treat `prototype` output as disposable. Do not merge a prototype into production code without reimplementing it to production standards and testing it.
- Invoke `improve-codebase-architecture` and `grill-with-docs` only when explicitly requested. Architecture suggestions must respect accepted ADRs and current invariants.
- Skills may draft an ADR as `Proposed`; only an explicit user decision can change it to `Accepted`.
- Do not automatically install, update, or enable additional third-party skills for this repository.

See `docs/agents/third-party-skills.md` for the installed set, source revision, and update procedure.

## Engineering Invariants

- Preserve original source text independently from synthesis text and alignment text.
- Audio and subtitle artifacts have independent states. Subtitle failure must not invalidate completed audio.
- Treat Azure word boundaries and local alignment output as timing candidates until they pass mapping and quality validation.
- Do not convert readability warnings into hard task failures unless an accepted contract requires it.
- REST retries must preserve the exact source span, record attempts, and never silently rerun completed chunks.
- Batch create/recovery paths must remain idempotent; ambiguous create responses must be reconciled before resubmission.
- Summary data must not overwrite a more complete job detail at the same or newer revision.
- Never log or export complete Azure keys, credentials, or unredacted sensitive diagnostics.

## Change Discipline

- Keep changes scoped to the requested behavior and preserve unrelated user changes.
- For a bug, add or update a regression test at the public seam that reproduces the real failure.
- For cross-language subtitle changes, run the relevant Chinese, English, Spanish, Japanese, and Korean fixtures when the shared pipeline is affected.
- For REST or Batch orchestration changes, test retry, cancellation/recovery, usage accounting, and artifact state transitions.
- For responsive UI changes, verify at least 1366x768, 1200x800, and 1080x720 with Playwright screenshots or equivalent browser checks.
- Before release packaging, run the repository's release consistency and artifact verification commands; passing local unit tests alone is not a release sign-off.

## Canonical Context

Read `CONTEXT.md` before architecture, domain-model, or cross-module work. It describes the current system and points to canonical operational documents. Keep future proposals in dated plan documents, not in `CONTEXT.md`.
