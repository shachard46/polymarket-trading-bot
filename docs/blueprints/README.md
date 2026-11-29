# Feature blueprints

Every new feature starts here, before any code or technical plan.

## Process

1. **Draft.** Claude writes `NNN-<name>.md` in plain language for the owner: why, goals, the design, what's out of scope, risks, open questions. No file names, constants or code.
2. **Discuss.** The owner and Claude change the blueprint until it's right. Decisions go into a "Decided" section.
3. **Approve.** The owner approves. The status line changes to `approved <date>`.
4. **Execution plan.** Only now Claude writes the technical plan (files, functions, tests, agent split) as `NNN-<name>.<stage>-plan.md` next to the blueprint. The owner reviews it before any code is written.
5. **Build and close.** After the work is merged, the status line says what's done, for example `stage 1 done 2026-12-05`.

## Status line values

`draft` → `approved <date>` → `in progress (stage N)` → `done <date>` (or `dropped <date>: <reason>`)

## Index

- [001 Overseer improvement program](001-overseer-improvement.md): clean data, price watch, more Overseer power used wisely
