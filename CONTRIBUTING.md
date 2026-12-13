# Contributing

Thanks for your interest. This is a personal system published as-is; issues and small, focused PRs are welcome.

- Keep the core stdlib-only; optional features (e.g. dense embeddings) must degrade gracefully.
- Preserve the invariants in `AGENTS.md` (append-only, fixed hash formula, gate-first writes, propose-only dream).
- Never include real memory contents, databases, credentials, or personal data in issues, tests, or fixtures — use fictional examples.
- Verify with `python3 -m compileall -q .` and the README quickstart in a scratch copy; report what you actually ran.
- By contributing you agree your contribution is licensed under Apache-2.0.
