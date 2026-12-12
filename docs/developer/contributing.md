# Contributing

Whether you want to report a bug, suggest a feature or change the code
yourself, this page shows you how. It covers the issue tracker, then how
maintainers, invited contributors and anyone working on their own fork set up a
checkout, run the tests and send a change. HybridInference is MIT-licensed (see
`LICENSE`), and bug reports, feature requests and design proposals are welcome
in the [issue tracker](https://github.com/HarvardMadSys/hybridInference/issues).

For security reasons, the maintainers and invited contributors write and review
the code in this repository. **Unsolicited pull requests are closed without
review**, so please open an issue instead.

Invitations go only to people who have already contributed to other
open-source projects. [Development process](development-process.md) shows how a
pull request is reviewed and merged, and the reviews that run every week and
month.

## Reporting bugs and proposing features

- **Bug reports**: open a
  [Bug report](https://github.com/HarvardMadSys/hybridInference/issues/new?template=bug_report.yml)
  with the commit SHA or image digest, your configuration with secrets
  removed, the logs, and steps a maintainer can replay without having to ask
  you anything. If you've already found the root cause or a failing test,
  include it.
- **Feature requests**: open a
  [Feature request](https://github.com/HarvardMadSys/hybridInference/issues/new?template=feature_request.yml)
  that describes the problem, the behavior you want and any alternatives you
  tried. You're welcome to add a suggested design, the modules it affects, or a
  detailed specification or prompt for a coding agent.
- **Design proposals**: if a change affects routing semantics, the database
  schema or a public HTTP surface, open an
  [RFC](https://github.com/HarvardMadSys/hybridInference/issues/new?template=rfc.yml)
  so everyone can agree on the design first.
- **Questions and security**: ask usage questions in
  [Discussions](https://github.com/HarvardMadSys/hybridInference/discussions).
  Report a security vulnerability privately through
  [GitHub Security Advisories](https://github.com/HarvardMadSys/hybridInference/security/advisories/new),
  not in a public issue.

## Getting set up

The rest of this page is for maintainers, invited contributors and anyone
changing their own fork: local development, tests and the checks a pull
request has to pass.

```bash
git clone <your-fork-url> hybridinference
cd hybridinference
git remote add upstream https://github.com/HarvardMadSys/hybridInference.git
git fetch upstream dev
git switch -c yourname/tests/routing-config-defaults upstream/dev
make setup-dev
```

Replace `yourname` with your GitHub username. To keep your main checkout free,
you can create the branch in a [worktree](https://git-scm.com/docs/git-worktree)
instead: `git worktree add -b <branch> ../hybridinference-<feature> upstream/dev`.
If you cloned upstream rather than a fork, start from `origin/dev` and push to
your fork remote.

`make setup-dev` creates `.venv` on Python 3.12, installs the project in
editable mode with the `dev` dependency group, and installs the pre-commit
hooks. [Installation](../operator/installation.md) lists the full
prerequisites. Every `make` target that runs Python goes through `uv run`; you
can override it, for example `make lint UV_RUN="uv run --active"`.

## Your first contribution

This walkthrough is an onboarding exercise for new lab members and invited
contributors, such as candidates working on an assigned task.

First run the [Quickstart](../operator/router-tutorial.md) or the
[source development setup](../operator/installation.md#development-checkout-no-docker),
so you can tell a failure your change causes from a setup problem. A local
example deployment is enough. Then pick something small: a bug you can
reproduce, a configuration case no test covers, or a confusing instruction.
Search the issues and tests before you start. For a larger feature, open a
feature request first so the behavior is agreed on before you write it.

A good first exercise is to test a routing-policy endpoint that uses an
environment-variable default, such as
`${TEST_ROUTING_ENDPOINT:-https://default.example}`. Read `_expand_env_value`
and `load_routing_config` in `apps/backend/routing/config.py`, and the tests in
`tests/unit/routing/test_config.py`. The gateway keeps its routing policy in the
database as JSON, but `load_routing_config` parses the same structure from a
file, which keeps the test self-contained. When the variable is unset you
should get the default URL, and when it's set it should win:

```python
@pytest.mark.parametrize("endpoint", [None, "https://override.example"])
def test_endpoint_env_default(tmp_path, monkeypatch, endpoint):
    monkeypatch.delenv("TEST_ROUTING_ENDPOINT", raising=False)
    if endpoint is not None:
        monkeypatch.setenv("TEST_ROUTING_ENDPOINT", endpoint)
    path = tmp_path / "routing.yaml"
    path.write_text(
        "remote_deployment:\n"
        "  - endpoint: ${TEST_ROUTING_ENDPOINT:-https://default.example}\n"
        "    models: [example-chat]\n"
    )

    config = load_routing_config(path)

    assert config.remote_deployment[0].endpoint == (endpoint or "https://default.example")
    assert config.remote_deployment[0].models == ["example-chat"]
```

Add the test only if the case isn't covered yet. For a bug fix, first make the
regression test fail on the original code, then change the smallest function
responsible until it passes. While you edit, run the focused tests:

```bash
uv run pytest -q tests/unit/routing/test_config.py
```

For a runtime change, repeat the affected request against your local gateway.
With the Quickstart's example running, `make build s=backend DISTRIBUTION=example`
rebuilds the backend, and `make smoke DISTRIBUTION=example` checks health, the
model list and a routed completion. A passing smoke test doesn't show that your
bug is fixed, so try the changed behavior too.

Before you open the pull request, run `make format`, `make lint` and
`make test`, plus the [frontend](#frontend) or [documentation](#documentation)
checks if they apply, and read through `git diff`. Push to your fork and open a
pull request against upstream `dev`, with a title such as
`test(routing): cover endpoint environment defaults`. In the template, list the
behavior you covered and the checks you ran. For a bug fix, add the
reproduction and the result before and after.

## Repository layout

```text
apps/
  backend/
    serving/      FastAPI gateway: HTTP surface, SSE streaming, provider
                  adapters, auth, storage, observability, admin API
    routing/      routing engine: routers, strategies, endpoint health,
                  circuit breaker
    migrations/   versioned schema migrations (`python -m migrations`)
  frontend/       Next.js web and admin console
config/
  examples/       example JSON documents (model catalog, routing policy, site
                  configuration, branding) to copy or import; never loaded
                  automatically
distributions/
  example/        the runnable example overlay the Quickstart uses; real
                  deployment overlays live in their own repositories
deploy/
  docker/         Dockerfiles and docker-compose.yml
  kubernetes/     example RBAC for discovering a proxy Pod's address
  systemd/        unit files for host-level deployments
  public-paths.json  the public path table
docs/             the doc site (MyST Markdown, built with Sphinx): user/,
                  operator/ and developer/ guides, locale/ translations
  agents/         design specs and plans, not part of the site
ops/              maintenance and CI helper scripts (admin, ci, db, dev), and
                  the OpenInfra reporter that GPU hosts run (openinfra)
tests/            unit/ and integration/ mirror apps/backend; external/ and
                  fixtures/ (see Tests below)
```

The backend packages, `serving` and `routing`, are rooted at `apps/backend`.
`make setup-dev` installs them into `.venv`; outside it, set
`PYTHONPATH=apps/backend`.

## Quality gates

| Command | What it runs |
|---|---|
| `make format` | `ruff format .`, then `ruff check --fix --unsafe-fixes .` |
| `make lint` | `ruff format --check .`, `ruff check --no-fix .`, `pydocstyle` |
| `make test` | `pytest -m "not external and not dbtest" -n auto --dist loadfile` |
| `make check` | `lint` + `test` |
| `make all` | `format` + `check` |

Nothing type-checks the backend. Style is enforced by tooling: ruff (line
length 100, target `py311`, rules `E`, `W`, `F`, `I`, `UP`, `B`, `C4`, `SIM`,
`TCH` and `RUF`) and pydocstyle (Google convention). pydocstyle skips `tests`,
`.venv`, `node_modules`, `apps/frontend`, `ops` and `docs`, so in practice it
enforces docstrings in `apps/backend`.

The pre-commit hooks cover ruff at the version CI uses, pydocstyle, `gitleaks`
secret scanning, the standard whitespace, YAML, JSON and TOML checks, and
eslint and prettier for `apps/frontend`. `pre-commit run --all-files` runs them
on the whole tree.

Before you open a pull request, run `make format` and make sure `make test`
passes.

## Tests

A test's marker decides its tier; the directories are only a convention. The
markers declared in `pyproject.toml` are `unit`, `integration`, `external` and
`dbtest`, and `--strict-markers` turns any other marker into an error.

| Tier | Lives in | Marker | In `make test`? |
|---|---|---|---|
| Unit, including the HTTP surface | `tests/unit/` | — | yes |
| Needs a live Postgres | mostly `tests/integration/` | `dbtest` | no |
| Hits live external servers | `tests/external/` | `external` | no |

Inside `tests/unit/` and `tests/integration/`, the directories mirror
`apps/backend`: put a test in the directory of the package whose code it
exercises. For example, the tests of `serving/storage/` are in
`tests/unit/serving/storage/`, and a test that sends a request through an HTTP
route belongs with the router that serves it, under
`tests/unit/serving/servers/routers/`. Three more directories cover the rest of
the repository: `deploy/`, `ops/`, and `repo/` for the documentation,
repository-wide scans and the suite's own helpers. A test that needs
PostgreSQL takes the same path under `tests/integration/`. Shared fixtures live
in `tests/fixtures/`, and `tests/fixtures/server_app.py` holds the app and
client fixtures that the `serving/servers/` tests use in both tiers.

A test module never imports another one. Imported by its dotted path, a module
loads a second time next to the copy pytest already collected. Put helpers and
fixtures that several modules share in `tests/fixtures/`;
`tests/unit/repo/test_tests_mirror_backend.py` fails on a module-to-module
import. To use a shared fixture, bind it under its name, as in
`store = grant_auth.store`. If you import it by name instead, ruff reports
every test parameter with that name as a redefinition (F811).

`testpaths` is `["tests", "distributions"]`, so the tests an overlay ships run
in the default suite too.

```bash
make test                              # the default suite
make test-verbose                      # same selection, serial, -vv
make test-cov                          # same selection, with coverage
make test-db                           # only -m dbtest
make test-all                          # everything except -m external
make test-external                     # only -m external

uv run pytest tests/unit/routing/test_manager.py           # one file
uv run pytest tests/unit/serving/storage/                  # one package
uv run pytest -m dbtest tests/integration/                 # one tier
```

The `dbtest` tier needs PostgreSQL. If you have Docker, `make test-db-local`
needs no setup. It starts one container for the whole machine
(`hybridinference-test-postgres` on `127.0.0.1:54329`, data in memory), gives
each checkout its own database, prepares it, and runs the tier with one worker
per CPU, up to eight. The container and databases are kept, so a re-run takes
about 15 seconds.

```bash
make test-db-local                                     # the dbtest tier
make test-db-local ARGS="tests/integration/migrations"  # narrower
eval "$(ops/dev/test-db-local.sh env)"                 # TEST_DB_* for plain pytest
make test-db-local-reset                               # start this worktree's databases afresh
make test-db-local-clean                               # drop removed worktrees' databases
make test-db-local-down                                # remove the container: every checkout's databases
```

Without that container, every test finds the database through
`tests/fixtures/postgres.py`, from `TEST_DB_HOST`, `TEST_DB_PORT`,
`TEST_DB_USER`, `TEST_DB_PASSWORD` and `TEST_DB_NAME` (defaults
`localhost:5432`, `postgres`/`postgres`, `hybridinference_test_db`). Starting
the database container is enough:

```bash
docker compose -f deploy/docker/docker-compose.yml --env-file .env up -d postgres
```

Each test process creates and migrates its own database the first time it
needs one. Before a run with `-n N`, you can do it up front with
`uv run python -m tests.fixtures.postgres prepare --workers N`. `make test-db`
sets `TEST_DB_REQUIRED=1`, as CI does. A database test that can't connect then
fails instead of skipping, and `TEST_DB_HOST` and `TEST_DB_PORT` must be set.

`make test` runs files in parallel. To debug a single failure, run it
serially, but check a suspected environment leak under `-n auto` as well: a
leak between files only shows up in the parallel run.

### Frontend

The console has its own gates, separate from the Python ones:

```bash
make frontend-install       # npm ci
make frontend-lint          # eslint, --max-warnings 0
make frontend-type-check    # tsc --noEmit
make frontend-test          # vitest run
make frontend-check         # all three

make check-all              # backend lint + test, then frontend-check
```

CI also runs `npm run format:check` (prettier) and
`npm audit --omit=dev --audit-level=high` in `apps/frontend`.

## Documentation

The docs are MyST Markdown, built by Sphinx from `docs/`. `docs/index.rst` is
the root: its toctrees list every page, grouped into three guides. Each guide
has its own directory and its own reader:

| Directory | Write for | For example |
|---|---|---|
| `docs/user/` | people with an account on a gateway who call its API, build applications on it or manage an organization in the console | sending requests, running batches, connecting Claude Code |
| `docs/operator/` | people who install, configure and run a gateway | adding models, routing, single sign-on, deployment, backups |
| `docs/developer/` | people who change the gateway's code | architecture, adapters, routing internals, contributing |

To decide where a new page goes, ask who will open it and what they'll do
next. If they'll call the API, it's a user page. If they'll change a setting,
the database or a deployment, it's an operator page. If they'll edit the
source, it's a developer page. When a topic spans two readers, split it: put
what a caller needs in the user guide, what the person running the gateway
needs in the operator guide, and link the two. Terms that every guide uses
belong in the shared `docs/glossary.md`.

Add a new page to a toctree in `docs/index.rst`, under its guide's caption. A
page that no toctree lists is an orphan, which Sphinx reports as a warning, and
warnings fail the build. Design records in `docs/agents/` are excluded from the
site, so they need no toctree entry and no translation.

Before you push, run the same checks CI runs:

```bash
make docs-verify
```

It builds the English and Chinese sites with warnings as errors, checks local
links, and checks that no translation has fallen back to English. `make docs`
builds the site alone, into `docs/build/html`.

The build also publishes an [llms.txt](https://llmstxt.org) index for language
models at the site root, `llms-full.txt` with every page's Markdown in one
file, and each page as Markdown next to its HTML (`routing.md` beside
`routing.html`). The [sphinx-llm](https://pypi.org/project/sphinx-llm/)
extension writes them during `make docs`, so a new page needs nothing more.

### Writing a page

Most readers arrive from a search or the sidebar with one task in mind. Write
for that reader:

- **Sound like a helpful colleague.** Be friendly and plain, and talk to the
  reader as "you". Use active voice, everyday words and short sentences;
  contractions are fine. Skip marketing, exclamation marks and filler, and
  words like "simply" or "just" that make a hard step sound easy.
- **Open by saying who the page is for and what they can do with it**, in the
  first paragraph, in your own words rather than a set formula.
- **Lead with the action or the answer.** Put exceptions and edge cases after
  it, and don't open a section with what the software lacks. When a rule would
  otherwise look arbitrary, give the short reason for it.
- **Write for the guide's reader.** A user page doesn't explain internals, and
  an operator page names a source file only when the operator will open or
  edit it. Developer pages can name code freely.
- **Name a file only when the reader will open or edit it.** Don't cite
  functions or line numbers to prove a statement; tests and review do that.
- **Describe the software as it is now.** What changed and how you checked it
  belong in the pull request or the release notes.
- **Leave out the details of any one installation.** Its hosts, model ids,
  accounts and measurements belong in that distribution's own documentation.
- **Use the words in the [Glossary](../glossary.md)**, and add a new term there
  first.
- **Keep a paragraph to one idea.** When it piles up conditions, turn it into a
  list or a table.
- **When a setting doesn't do what its name suggests, say so in one
  sentence**, add it to
  [Settings that currently have no effect](../operator/configuration.md#settings-that-currently-have-no-effect),
  and open an issue.

### Translations

The site is published in English and Chinese, and each translation is attached
to one English paragraph. When you change the English, update the Chinese in
the same pull request. Every page has its own catalog,
`docs/locale/zh_CN/LC_MESSAGES/<guide>/<page>.po`, and
[Translating the Docs and the Console](translations.md) walks you through it.

## Proposing a change

- **Pull requests are for maintainers and invited contributors.** Unsolicited
  pull requests are closed without review. If a maintainer invited you to open
  one from a fork, link the issue or name the maintainer who invited you in the
  description.
- **Branch off `dev`, not `main`.** Pull requests target `dev`; CI runs on pull
  requests against `main` and `dev`.
- **Name branches `<user>/<scope>/<feature-name>`**, e.g.
  `jane/routing/weighted-fallback`.
- **Write commit and pull-request titles as conventional commits**:
  `type(scope): summary`, e.g. `fix(routing): keep the fallback route on 429`.
  Each pull request is squashed into one commit on `dev`, so its title becomes
  the commit subject.
- Keep a pull request to one feature or fix, update the docs in the same change,
  and add tests for new behavior.
- Call out changes to API behavior, configuration, defaults or the database
  schema, with migration steps and any limits on rolling back. See
  [Releases and upgrades](../operator/releases.md#compatibility-and-breaking-changes).
- Don't commit to `main` or `dev` directly.

### What CI will run

The `CI` workflow (`.github/workflows/ci.yml`) runs the jobs that matter for
the paths a pull request touches:

| Job | What it does |
|---|---|
| Backend Quality | `ruff format --check`, `ruff check --no-fix`, `pydocstyle` |
| Frontend Quality | prettier, eslint, `tsc --noEmit`, vitest, `npm audit` |
| Site UI Containers | builds the frontend image with no module and with the example's Site UI module, requires a module build that lacks its context to fail, and checks how the running example serves its assets |
| Docs Build | `make docs-verify` |
| `test` | pytest in four shards for the default selection, plus a `db` shard that runs the `dbtest` tier against PostgreSQL |
| Security Scan | `gitleaks detect` over the tree, then `pip-audit` against the exported production requirements |
| `docker-build` | builds the affected images, then starts the runnable example and smokes it |
| Tutorial E2E | runs the Quickstart's `make up` → `make smoke` → `make demo` → `make demo-smoke` sequence |
| CI Gate | aggregates the results of the jobs above into one check |

Because CI runs `dbtest`, a change can pass `make test` and still fail in CI.
If you touch storage (`apps/backend/serving/storage/`), SQL, the schema, auth
or a database test, run `make test-db-local`, or `make test-db` against your
own PostgreSQL, before you push. If a pull request shows no CI run at all,
check it for a merge conflict: a conflicted pull request doesn't trigger the
`pull_request` workflow.
