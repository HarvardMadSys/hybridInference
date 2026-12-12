# Development process

This page describes how a change reaches HybridInference, and the reviews that
run on a schedule besides. The lab's other repositories follow the same
process.

![Every pull request: an issue, filed by the community or the team, is implemented by a core developer on a branch from dev. One or more coding agents review the pull request. Most pull requests then merge into dev; one that changes the architecture first waits for another core developer to review it. The community contributes issues only, and new code contributors must already have contributed to other open-source projects. On a schedule: every week agents review and refactor the system for security, efficiency and performance, and production measurements find problems; both open pull requests that go through the same review. Every week a lightweight human code review, and every month a comprehensive one, read what merged and keep the team on the same page.](images/development-process.svg)

## Who contributes what

- **Core developers** write, review and merge the code, working with coding
  agents.
- **The community contributes issues**: bug reports, feature requests and
  design proposals, as [Contributing](contributing.md#reporting-bugs-and-proposing-features)
  describes. For security reasons we do not take pull requests from the
  community; one that arrives is closed without review, and its idea is
  welcome as an issue.
- **New code contributors** join by invitation from a core developer, and only
  if they have already contributed to other open-source projects.

## Every pull request

1. **Issue.** Work starts from an issue, whether the community filed it, a core
   developer opened it or a scheduled review found it.
2. **Branch and build.** A core developer branches from `dev`, makes the
   change and runs the [quality gates](contributing.md#quality-gates).
3. **Agent review.** One or more coding agents review every pull request. The
   author fixes or answers each finding, and CI must pass on the head commit.
4. **Merge.** Most pull requests then merge, squashed into `dev`.
5. **An architecture change also gets a human review.** When a pull request
   changes the system's architecture, its author asks another core developer
   to look at it before it merges.

A change reaches `main`, and the published images, only through a release; see
[Releases and upgrades](../operator/releases.md).

## On a schedule

| Cadence | Who | What | Result |
|---|---|---|---|
| Weekly | Agents | Review and refactor the system, scanning its security, efficiency and performance | Pull requests, which go through the same agent review |
| Weekly | Production measurements | Measure the production system | Pull requests that fix what the measurements find |
| Weekly | The team | A lightweight human code review of what merged | Everyone on the same page; follow-up issues |
| Monthly | The team | A comprehensive human code review of the system | The same, in depth |
