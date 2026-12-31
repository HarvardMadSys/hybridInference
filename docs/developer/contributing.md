# Contributing

HybridInference is MIT-licensed (see `LICENSE`). Bug reports, feature requests
and design proposals are welcome in the
[issue tracker](https://github.com/HarvardMadSys/hybridInference/issues).

For security reasons, only maintainers and invited contributors write and
review code. **Unsolicited pull requests are closed without review**, so open
an issue instead. Invitations go only to people with earlier open-source
contributions. [Development process](development-process.md)
covers review, merging and the weekly and monthly reviews.

## Reporting bugs and proposing features

- A
  [Bug report](https://github.com/HarvardMadSys/hybridInference/issues/new?template=bug_report.yml)
  needs the commit SHA or image digest, your configuration with secrets
  removed, the logs, and steps a maintainer can replay without asking you
  anything. Add the root cause or a failing test if you have one.
- A
  [Feature request](https://github.com/HarvardMadSys/hybridInference/issues/new?template=feature_request.yml)
  describes the problem, the behavior you want and the alternatives you tried.
  Optionally add a design, the affected modules, or a spec or prompt for a
  coding agent.
- An
  [RFC](https://github.com/HarvardMadSys/hybridInference/issues/new?template=rfc.yml)
  comes first for a change to routing semantics, the database schema or a
  public HTTP surface.
- Ask usage questions in
  [Discussions](https://github.com/HarvardMadSys/hybridInference/discussions).
  Report a security vulnerability privately through
  [GitHub Security Advisories](https://github.com/HarvardMadSys/hybridInference/security/advisories/new),
  never in a public issue.

## Getting set up

The rest of this page is for maintainers, invited contributors and anyone
changing their own fork.

```bash
git clone <your-fork-url> hybridinference
cd hybridinference
git remote add upstream https://github.com/HarvardMadSys/hybridInference.git
git fetch upstream dev
git switch -c yourname/tests/routing-config-defaults upstream/dev
make setup-dev
```

Use your GitHub username for `yourname`. From a clone of upstream rather than a
fork, branch from `origin/dev` and push to your fork's remote. A
[worktree](https://git-scm.com/docs/git-worktree) keeps your main checkout
free: `git worktree add -b <branch> ../hybridinference-<feature> upstream/dev`.

`make setup-dev` creates `.venv` on Python 3.12, installs the project editable
with the `dev` dependency group, and installs the pre-commit hooks
([Installation](../operator/installation.md) lists the prerequisites). Python
`make` targets run through `uv run`; override it with `UV_RUN`, as in
`make lint UV_RUN="uv run --active"`.

## Your first contribution

This is for new lab members and invited contributors, such as candidates on
an assigned task. Run the [Quickstart](../operator/router-tutorial.md) or the
[source development setup](../operator/installation.md#development-checkout-no-docker)
first (a local example deployment is enough) so setup problems don't look like
your bugs. Search the issues and tests, then pick something small: a
reproducible bug, an untested configuration case, a confusing instruction. A
larger feature needs a feature request first.

For example, test a routing-policy endpoint whose value is
`${TEST_ROUTING_ENDPOINT:-https://default.example}`: unset, the variable gives
the default URL; set, it wins. The code is `_expand_env_value` and
`load_routing_config` in `apps/backend/routing/config.py`, tested in
`tests/unit/routing/test_config.py`. The gateway keeps its routing policy in
the database, but `load_routing_config` parses the same JSON from a file, so
the test is self-contained:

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

Add it only if the case isn't covered. For a bug fix, make the regression test
fail on the original code first, then fix the smallest function responsible.
Run the focused tests:

```bash
uv run pytest -q tests/unit/routing/test_config.py
```

For a runtime change, also repeat the affected request against your local
gateway. With the Quickstart's example running,
`make build s=backend DISTRIBUTION=example` rebuilds the backend.
`make smoke DISTRIBUTION=example` checks only health, the model list and a
routed completion, so try the changed behavior yourself.

Then run `make format`, `make lint`, `make test` and any
[frontend](#frontend) or [documentation](#documentation) checks, read your
`git diff`, and open the pull request from your fork against upstream `dev`,
titled like `test(routing): cover endpoint environment defaults`. In the
template, list the behavior covered and the checks run, plus, for a bug fix,
the reproduction and the before and after results.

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
benchmark/        local gateway performance benchmarks and shared tooling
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
| `make lint` | `ruff format --check .`, `ruff check --no-fix .` |
| `make test` | `pytest -m "not external and not dbtest" -n auto --dist loadfile` |
| `make check` | `lint` + `test` |
| `make all` | `format` + `check` |

Nothing type-checks the backend. Ruff enforces style (line length 100, target
`py311`, rules `E`, `W`, `F`, `I`, `UP`, `B`, `C4`, `SIM`, `TCH`, `RUF` and
`D`). The `D` rules check Google-convention docstrings everywhere except
`tests`, `ops` and `docs`.

The pre-commit hooks run ruff at the version CI uses, `gitleaks`
secret scanning, the standard whitespace, YAML, JSON and TOML checks, and
eslint and prettier for `apps/frontend`. `pre-commit run --all-files` runs them
on the whole tree.

## Tests

A test's marker decides its tier; the directories are only a convention.
`pyproject.toml` declares the markers `unit`, `integration`, `external` and
`dbtest`, and `--strict-markers` makes any other marker an error.

| Tier | Lives in | Marker | In `make test`? |
|---|---|---|---|
| Unit, including the HTTP surface | `tests/unit/` | — | yes |
| Needs a live Postgres | mostly `tests/integration/` | `dbtest` | no |
| Hits live external servers | `tests/external/` | `external` | no |

`tests/unit/` and `tests/integration/` mirror `apps/backend`: `serving/storage/`
is tested in `tests/unit/serving/storage/`, and an HTTP-route test goes with
its router under `tests/unit/serving/servers/routers/`. `benchmark/`, `deploy/`, `ops/` and
`repo/` (documentation, repository-wide scans, the suite's helpers) cover the
rest. Shared fixtures live in `tests/fixtures/`; `server_app.py` there has the
app and client fixtures for the `serving/servers/` tests in both tiers.
`testpaths` is `["tests", "distributions"]`, so overlay tests run by default.

A test module never imports another: it would load a second time beside
pytest's copy, and `tests/unit/repo/test_tests_mirror_backend.py` fails. Put
shared code in `tests/fixtures/`, and bind a shared fixture under its name
(`store = grant_auth.store`); a `from` import makes ruff flag every test
parameter of that name as a redefinition (F811).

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

The `dbtest` tier needs PostgreSQL. With Docker, `make test-db-local` needs no
setup: it starts one container per machine (`hybridinference-test-postgres-16`
on `127.0.0.1:54330`, data in memory), gives each checkout its own prepared
database, and runs the tier with one worker per CPU, up to eight. The container
and databases are kept, so a re-run takes about 15 seconds.

```bash
make test-db-local                                     # the dbtest tier
make test-db-local ARGS="tests/integration/migrations"  # narrower
eval "$(ops/dev/test-db-local.sh env)"                 # TEST_DB_* for plain pytest
make test-db-local-reset                               # start this worktree's databases afresh
make test-db-local-clean                               # drop removed worktrees' databases
make test-db-local-down                                # remove the container: every checkout's databases
```

Otherwise, say which PostgreSQL to use: `tests/fixtures/postgres.py` reads
`TEST_DB_HOST` and `TEST_DB_PORT`. They have no default, because
`localhost:5432` may be a real deployment's database. With neither set, the
database tests skip; with only one, the run stops with an error. The Compose
database is enough:

```bash
docker compose -f deploy/docker/docker-compose.yml --env-file .env up -d postgres
export TEST_DB_HOST=localhost TEST_DB_PORT=5432  # the port is DB_PORT in .env
```

`TEST_DB_USER` and `TEST_DB_PASSWORD` both default to `postgres`. For the
Compose database, set them to the `DB_USER` and `DB_PASSWORD` that `.env` had
when the database was created: with any other login, the tests skip.
`TEST_DB_NAME` defaults to `hybridinference_test_db`.

Each test process creates and migrates its own database on first use;
`uv run python -m tests.fixtures.postgres prepare --workers N` does it up front
for `-n N`. `make test-db` sets `TEST_DB_REQUIRED=1`, as CI does: a database
test that can't connect fails instead of skipping, and `TEST_DB_HOST` and
`TEST_DB_PORT` must be set.

A test that needs a database to itself takes a copy of a migrated one from
`tests/fixtures/migrations.py` (`migrated_database()`). Only a test of a
migration runs the migrations, on a `scratch_database()`.

`make test` runs files in parallel. Debug a single failure serially, but
leaks between files show up only under `-n auto`.

### Frontend

The console's gates:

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

The docs are MyST Markdown built by Sphinx from `docs/`. The toctrees in
`docs/index.rst` list every page in three guides:

| Directory | Write for | For example |
|---|---|---|
| `docs/user/` | people with an account on a gateway who call its API, build applications on it or manage an organization in the console | sending requests, running batches, connecting Claude Code |
| `docs/operator/` | people who install, configure and run a gateway | adding models, routing, single sign-on, deployment, backups |
| `docs/developer/` | people who change the gateway's code | architecture, adapters, routing internals, contributing |

Split a topic that spans two readers and link the halves. Shared terms go in
`docs/glossary.md`. Add each new page to a toctree in `docs/index.rst` under
its guide's caption: an unlisted page is a warning, and warnings fail the
build. Design records in `docs/agents/` aren't part of the site. Before you
push, run what CI runs:

```bash
make docs-verify
```

The docs targets use `uv` to run the `docs` dependency group in an isolated
Python 3.13 environment. This leaves the gateway’s `.venv` unchanged.

`make docs-verify` builds the English and Chinese sites with warnings as errors and checks
local links and that no translation has fallen back to English. `make docs`
builds only the site, into `docs/build/html`. Its
[sphinx-llm](https://pypi.org/project/sphinx-llm/) extension also publishes an
[llms.txt](https://llmstxt.org) index, `llms-full.txt` with every page's
Markdown, and each page's Markdown beside its HTML (`routing.md` next to
`routing.html`), new pages included.

### Writing a page

- Write like a helpful colleague: "you", active voice, everyday words, short
  sentences, contractions. No marketing, exclamation marks, filler, or
  "simply" and "just" for a hard step.
- Open with a sentence or two that say what the page covers, so readers know
  at once whether they're in the right place. Skip "This page shows you how".
- Lead with the action or the answer, then the exceptions. Don't open a
  section with what the software lacks. Give the short reason for a rule that
  would otherwise look arbitrary.
- Write for the guide's reader. User pages don't explain internals; operator
  pages name a source file only if the operator will open or edit it;
  developer pages name code freely but don't cite functions or line numbers as
  proof.
- Describe the software as it is now; history and verification go in the
  pull request or release notes.
- Leave out any one installation's hosts, model ids, accounts and
  measurements.
- Use the [Glossary](../glossary.md)'s words, adding new terms there first.
- Keep a paragraph to one idea; turn a pile of conditions into a list or a
  table.
- When a setting doesn't do what its name suggests, say so in one sentence, add
  it to
  [Settings that currently have no effect](../operator/configuration.md#settings-that-currently-have-no-effect),
  and open an issue.

### Translations

The site is published in English and Chinese, one translation per English
paragraph. Update the Chinese in the same pull request as the English, in the
page's catalog `docs/locale/zh_CN/LC_MESSAGES/<guide>/<page>.po`; see
[Translating the Docs and the Console](translations.md).

## Proposing a change

- If a maintainer invited you to open a pull request from a fork, link the
  issue or name that maintainer in the description.
- Branch off `dev`, not `main`, and target your pull request at `dev`. Never
  commit to `main` or `dev` directly. CI runs on pull requests against `main`
  and `dev`.
- Name branches `<user>/<scope>/<feature-name>`, for example
  `jane/routing/weighted-fallback`.
- Write commit and pull-request titles as conventional commits,
  `type(scope): summary`, for example
  `fix(routing): keep the fallback route on 429`. Each pull request is squashed
  into one commit on `dev`, so its title becomes the commit subject.
- Keep a pull request to one feature or fix, with tests for new behavior and
  the docs updated in the same change.
- Call out changes to API behavior, configuration, defaults or the database
  schema, with migration steps and any limits on rolling back. See
  [Releases and upgrades](../operator/releases.md#compatibility-and-breaking-changes).

### What CI will run

The `CI` workflow (`.github/workflows/ci.yml`) runs the jobs relevant to the
paths a pull request touches:

| Job | What it does |
|---|---|
| Backend Quality | `ruff format --check`, `ruff check --no-fix` |
| Frontend Quality | prettier, eslint, `tsc --noEmit`, vitest, `npm audit` |
| Site UI Containers | builds the frontend image with no module and with the example's Site UI module, requires a module build that lacks its context to fail, and checks how the running example serves its assets |
| Docs Build | `make docs-verify` |
| `test` | pytest in four shards for the default selection, plus a `db` shard that runs the `dbtest` tier against PostgreSQL |
| Security Scan | `gitleaks detect` over the tree, then `pip-audit` against every exported requirement, development and documentation tools and the optional Nimbus manager included |
| `docker-build` | builds the affected images, then starts the runnable example and smokes it |
| Tutorial E2E | runs the Quickstart's `make up` → `make smoke` → `make demo` → `make demo-smoke` sequence |
| CI Gate | aggregates the results of the jobs above into one check |

CI installs the packages in `uv.lock`, as the backend image does, and fails if
the file doesn't match `pyproject.toml`. After you change a dependency, run
`uv lock` and commit both files.

CI runs `dbtest`, which `make test` skips. If you touch storage (`apps/backend/serving/storage/`), SQL, the schema, auth or a
database test, run `make test-db-local`, or `make test-db` against your own
PostgreSQL, before you push. A merge conflict stops the `pull_request`
workflow, so a pull request with no CI run may have one.
