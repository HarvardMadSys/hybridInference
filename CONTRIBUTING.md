# Contributing

The full contribution guide is part of the developer documentation:
**[doc.hybridinference.org/developer/contributing.html](https://doc.hybridinference.org/developer/contributing.html)**,
with its source in [`docs/developer/contributing.md`](docs/developer/contributing.md)
(edit the source, not a copy). For release identity, support and upgrades, see
[Releases and upgrades](docs/operator/releases.md).

## External contributors: open an issue

HybridInference is MIT-licensed, and bug reports, feature requests and design
proposals are welcome through
[GitHub Issues](https://github.com/HarvardMadSys/hybridInference/issues).

For security reasons, code changes in this repository are authored and reviewed
by the maintainers and invited contributors. **Unsolicited pull requests are
closed without review** — open an issue instead. If you have already tracked
down the root cause, a minimal reproduction, or a concrete specification (or
coding-agent prompt) for a change, include it in the issue.

We invite new code contributors only if they have already contributed to other
open-source projects.

Report security vulnerabilities as [SECURITY.md](SECURITY.md) describes, not in
a public issue.

## How changes are reviewed

[Development process](docs/developer/development-process.md) illustrates the
whole flow. In short: one or more coding agents review every pull request, and
most then merge; one that changes the architecture also waits for another core
developer's review.
Every week agents scan the system for security, efficiency and performance
problems, and production measurements open pull requests to fix what they
find. The team holds a lightweight human code review every week and a
comprehensive one every month.

## Maintainers and invited contributors

If a maintainer invited you to submit a pull request (for example, as a lab
collaborator or for an assigned onboarding task), start with the
[first contribution walkthrough](docs/developer/contributing.md#your-first-contribution)
and note the linked issue or inviting maintainer in your pull-request
description:

- **Branch off `dev`, not `main`**, and target `dev`.
- **Run `make format` and `make test` first.** CI also runs the `dbtest` tier,
  which `make test` skips, so a storage or auth change can pass locally and
  fail in CI; run that tier with `make test-db-local` (Docker) or `make test-db`
  against your own PostgreSQL.
- **Write the title as a conventional commit**, `type(scope): summary`. `dev` is
  squash-merged, so the title becomes the commit subject.
