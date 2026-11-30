# Third-Party Engineering Skills

## Source

- Repository: `mattpocock/skills`
- Installed revision: `e9fcdf95b402d360f90f1db8d776d5dd450f9234`
- Installed into the user Codex skill directory, not vendored into this repository.

## Enabled Set

| Skill | Purpose in SuPeiYin | Invocation |
|---|---|---|
| `diagnosing-bugs` | Reproduce and isolate correctness or performance regressions before fixing them | Automatic when relevant |
| `tdd` | Add behavior-first regression coverage at existing public seams | Automatic when relevant |
| `prototype` | Compare disposable state or UI alternatives before production implementation | Automatic when explicitly exploring a design |
| `codebase-design` | Shared vocabulary for deliberate module and seam design | Automatic when architecture work needs it |
| `improve-codebase-architecture` | Produce a scoped architecture review | Explicit only |
| `grilling` | Structured questioning used by design-review skills | Companion only |
| `domain-modeling` | Clarify domain language during an explicit design session | Companion only |
| `grill-with-docs` | Draft domain/ADR updates while challenging a design | Explicit only |

## Deliberately Not Enabled

- `setup-matt-pocock-skills`: project configuration is maintained manually to prevent generated rules from overriding existing decisions.
- Issue-tracker skills such as `to-tickets` and `triage`: this directory is not currently configured with its own canonical issue tracker.
- `code-review` and `implement`: the current Codex workflow already provides implementation and review behavior, and these skills assume issue-tracker conventions that are not configured here.

## Update Procedure

1. Review upstream changes and compare every installed `SKILL.md` with the pinned revision.
2. Confirm that no skill changes project files, issue-tracker policy, git behavior, or acceptance criteria by default.
3. Update skills one at a time and run a representative dry task before updating the recorded revision.
4. Never update skills automatically as part of application build, test, startup, or release packaging.

## Conflict Resolution

The precedence in the root `AGENTS.md` is authoritative. A skill supplies a work method only. When a skill conflicts with an accepted ADR, current public contract, repository rule, or explicit user requirement, follow the project source and record the conflict rather than silently reconciling it.
