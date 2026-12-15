# injection-check: agent instructions

## Context

- If `.agent-context.local.md` exists, read it before working. It points to the owner's private notes outside this repository: read them, never edit them, never copy their content here.
- At the end of a session, put a short summary in your final reply (decisions, results, open questions, next steps) so the owner can file it in those notes. Do not write it to a tracked file.

## This repository is public

- Never commit text from the private notes, absolute local paths, names of clients or companies the owner works with, credentials, tokens or `.env*` files.
- `.agent-context.local.md` stays ignored. Do not remove it from `.gitignore`.
- Datasets, weights, checkpoints and heavy outputs stay out of git. Document how to download or regenerate them. Small results (tables, plots) go in `eval/results/`.
- Everything tracked is in English: README, code, comments, commit messages.

## Experiments

- Reproducible: fixed seeds, pinned dependency versions, exact commands in the README.
- Report what was measured, negative and inconclusive results included, and say what was not tested.
- Never invent numbers. A result without the command that produced it does not go in the README.

## Git

- Work on `main` and commit locally when a step is done.
- Do not push, create a remote or change the repository visibility unless the owner asks.
