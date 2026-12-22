# Development process

Every change starts as an issue and merges into `dev` after agent review. The
lab's other repositories work the same way.

![Every pull request starts from an issue, is built by a core developer on a branch from dev, reviewed by coding agents and merged into dev; an architecture change also needs another core developer's review. Weekly agent reviews and production measurements open pull requests that go through the same review, and weekly and monthly human code reviews read what merged.](images/development-process.svg)

## Who contributes what

- Core developers write, review and merge code with coding agents.
- The community files issues: bugs, feature requests, design proposals
  ([Contributing](contributing.md#reporting-bugs-and-proposing-features)). For
  security, community pull requests are closed unreviewed; file the idea as an
  issue instead.
- New code contributors join by a core developer's invitation, and only after
  contributing to other open-source projects.

## Every pull request

1. Start from an issue: community-filed, opened by a core developer or found by
   a scheduled review.
2. A core developer branches from `dev`, makes the change and runs the
   [quality gates](contributing.md#quality-gates).
3. Coding agents review it. The author fixes or answers every finding, and CI
   must pass on the head commit.
4. An architecture change also needs another core developer's review.
5. Squash-merge into `dev`.

Only a [release](../operator/releases.md) moves a change to `main` and the
published images.

## On a schedule

| Cadence | Who | What | Result |
|---|---|---|---|
| Weekly | Agents | Review and refactor for security, efficiency and performance | Agent-reviewed pull requests |
| Weekly | Production measurements | Measure production | Pull requests fixing what they find |
| Weekly | The team | Light human review of what merged | Shared understanding; follow-up issues |
| Monthly | The team | Thorough human review of the system | The same, in depth |
