# Group serving's top-level modules into packages

Status: in progress. Phase 1 is implemented: `openai_chat_serializer`,
`request_limits`, `responses_translator` and `structured_output` are in
`serving/protocols/`, with an alias at each old path. Phases 2 to 5 wait for
the work section 3 names.

Purpose: put the modules at the top of `apps/backend/serving/` into packages
that say what they are, without breaking an import path that code outside this
repository uses and without colliding with work in progress. A phase moves
files and the references to them. Requests, responses, stored data and settings
do not change; section 4 lists what does.

## 1. Starting point

The top of `apps/backend/serving/` holds 31 modules (about 17,800 lines) beside
16 packages. They are four kinds of thing: the formats of the inference protocols,
money, accounts and model access, and a few foundations and contract surfaces.
Since #1910 and #1915 the tests mirror `apps/backend`, so most of the 37 test
modules directly in `tests/unit/serving/` and the 3 in
`tests/integration/serving/` test one of these modules.

A move must not collide with:

- **Active records.** The [inference entry split](../specs/2026-11-11-inference-entry-split-design.zh.md)
  is in progress (`servers/handoff.py`, `servers/concurrency.py`, and the spend
  budget as an open gate in its section 4.5). The
  [shared spend plan](2026-11-14-shared-spend-admission-and-settlement.md) is
  implemented but not activated; its section 7 is open. Of the organizations
  records ([admin console](../specs/2026-11-18-organization-admin-console-design.md),
  [platform administrator](../specs/2026-11-21-platform-organizations-design.md),
  [the 0015 organizations](../specs/2026-11-28-drop-legacy-organizations-design.md)),
  release 2 of the last is not merged.
- **Open pull requests** (11 on 2026-11-29). #1733 changes `exceptions.py` and
  `schemas_admin.py`. #1625 adds a module that imports `accounting_api`,
  `exceptions` and `schemas_auth`, and names `serving/auto_mode.py` in a
  comment. The others (#1461, #1636, #1637, #1725, #1924, #1926, #1927, #1928
  and #1929) touch no top-level module, and none names a phase 1 path.
- **The documented extension API** ([Backend Extensions](../../developer/backend-extensions.md)):
  `serving.servers.registry.register_adapter_factory`,
  `serving.agent_access.register_agent_access_policy`,
  `serving.admin.provider_quotas.register_quota_fetcher` and
  `uvicorn serving.servers.app:app`. Only `agent_access` is a top-level module,
  but a quota fetcher returns `ProviderQuotaResult` from `schemas_admin`, which
  the example extension imports.
- **The FreeInference overlay.** Its CI runs its guards against the pinned
  upstream (`overlay-guards`). Of the top-level modules it imports
  `serving.schemas_admin`, `serving.agent_access` and `serving.extensions`.
- **The cloud agent's contracts.** AGENTS.md section 6.6 names `grants.py`,
  `grant_auth.py`, `model_catalog.py`, `reserved_models.py` and
  `model_access.py` as the gateway's side of them.

## 2. Target layout

In the tables, "Imported by" counts files: under `apps/backend` by package
(`top` is another top-level module), then under `tests/`. The counts come from an
AST walk of every tracked `.py` file that resolves absolute, relative and
`from serving import x` imports. "C" is the number of commits on `dev` since
2026-11-01 that change the file. "Named by" lists documents and outside code
that name the module's path.

Rules for every phase:

- A module keeps its file name, minus a part the package already says:
  `spend_ledger.py` becomes `spend/ledger.py`, `schemas_admin.py` becomes
  `api_schemas/admin.py`.
- A new package never takes the name of a module that keeps an old path. The
  import system finds a package directory before a module file of the same
  name, silently (checked on 3.11, 3.12 and 3.13), so `serving/accounting/`
  would hide `serving/accounting.py`. Hence `spend/`, and `api_schemas/` rather
  than `schemas/`.
- A new package's `__init__.py` holds a docstring only. Without re-exports, a
  name has one path besides its alias.
- A test moves with the module it tests, to the mirrored directory. A test
  across layers stays (`test_cache_evidence_three_state_e2e.py`).
- No module is added at the top of `serving`; the guard in section 6 lists the
  ones there.

### `serving/protocols/` (new): the formats of the inference protocols

What the gateway does to the bodies of Chat Completions, Messages and Responses
requests and replies. None of these modules opens a connection or touches
storage; a structured-output retry or a stream source is passed in by its
caller.

The name is open for review: `routing/protocols.py` holds `typing.Protocol`
interfaces (`RouterProtocol`). Phase 2 confirms `protocols`, or renames the
package and points the phase 1 aliases at the new path, before more modules
join it.

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `openai_chat_serializer` | 163 | Chat serializer modes: strict OpenAI or reasoning passthrough | servers 2; tests 1 | — | none, 0 | 1 |
| `request_limits` | 169 | Element limits of the three request bodies, checked before validation | servers 3, batch 2; tests 6 | — | none, 1 | 1 |
| `responses_translator` | 985 | The Responses API to and from Chat Completions, streams included | servers 1, batch 1; tests 5 | — | none, 5 | 1 |
| `structured_output` | 579 | `response_format` checks, prompt instructions, bounded re-asks | servers 1, adapters 1; tests 1 | — | none, 2 | 1 |
| `stream` | 333 | SSE chunk builders and the bounded upstream reader | adapters 4, servers 3, top 1; tests 10 | provider-adapters.md (adapter sample) | none, 1 | 2 |
| `schemas` | 323 | OpenAI-compatible request and response models | servers 5, batch 3, top 1; tests 6 | provider-adapters.md, zh_CN | none, 4 | 2 |

### `serving/spend/` (new): what a request costs, and what may still be spent

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `accounting` | 308 | The ledger currency and its money rules (`AccountingPolicy`) | servers 18, top 9, storage 6, shared_spend 5, config 1, observability 1; tests 29; ops 1 | accounting.md, zh_CN | #1625 (a test), 1 | 3 |
| `accounting_api` | 271 | Native amounts beside the USD compatibility fields | servers 6, top 5; tests 2 | — | #1625; organizations, 2 | 3 |
| `pricing` | 402 | Time-aware upstream prices | servers 8, routing 2, adapters 1, batch 1, pricing_sources 1; tests 6 | — | none, 1 | 3 |
| `quota` | 511 | Account, key and project cost quotas, and their one 429 | servers 7, top 4, shared_spend 1, storage 1; tests 20 | architecture.md, zh_CN; shared spend plan; organizations record | shared spend plan; entry split 4.5; organizations, 9 | 3 |
| `spend_ledger` | 1229 | Spend the counters do not show yet: requests in flight, costs not written | servers 8, shared_spend 2, batch 1, top 1; tests 23 | architecture.md, zh_CN; shared spend plan; organizations record | shared spend plan; entry split 4.5; organizations, 8 | 3 |

`shared_spend/` and `pricing_sources/` are packages already and stay;
`python -m serving.shared_spend` is an operator command.

### `serving/accounts/` (new): groups of accounts and their rules

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `organizations` | 1186 | The organization member rule, and how an organization is shown | servers 17, auth 1, top 1; tests 9 | organizations records | organizations, 2 | 4 |
| `user_tags` | 331 | Tags of accounts, and the limits a tag holds its members to | servers 8, top 3, storage 1; tests 2 | user-tags.md, zh_CN (a link) | none, 1 | 4 |

### `serving/api_schemas/` (new): models of the console and Admin APIs

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `schemas_admin` | 3700 | Admin API models; the quota fetchers' result types | servers 27, admin 1, routing 1; tests 17; example extension 1 | example extension; overlay (2 files) | #1733, 29 | 4 |
| `schemas_auth` | 967 | Sign-in, account and user models | servers 11, auth 2, top 1; tests 10 | organizations record | #1625, organizations, 17 | 4 |
| `schemas_config` | 500 | Configuration admin models | servers 3; tests 3 | — | none, 8 | 4 |
| `schemas_organization` | 608 | Organization route models | servers 4, top 2; tests 1 | — | organizations, 2 | 4 |

### `serving/models/` (new): which models a caller may use, and how

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `model_access` | 407 | Who may use a model: the one access check | servers 15, top 4, analytics 1, batch 1, storage 1; tests 11 | AGENTS.md 6.6; architecture.md, zh_CN; organizations record | none open (#1913 merged 2026-11-29), 7 | 5 |
| `reserved_models` | 294 | Models reserved for an application that holds its users' keys | analytics 1, config 1, servers 1, top 1; tests 2 | AGENTS.md 6.6 | none open (#1913), 1 | 5 |
| `model_effort_capabilities` | 138 | The effort levels a listed model's routes deliver | servers 3, top 1; tests 1 | — | none, 2 | 5 |
| `auto_mode` | 726 | `auto-*` models: candidates, the rewritten request, the hidden choice | servers 6, batch 1; tests 3 | — | #1625 (a comment), 4 | 5 |

`model_access` becomes `models/access.py` and `model_effort_capabilities`
becomes `models/effort_capabilities.py`.

### `serving/auth/` (exists): gains `setup_state`

| Module | Lines | What it does | Imported by | Named by | Active work, C | Phase |
|---|---|---|---|---|---|---|
| `setup_state` | 265 | First-run setup: the first account is an administrator | servers 7, auth 1; tests 8 | — | none, 0 | 2 |

### Staying at the top

| Module | Lines | Imported by | Why it stays |
|---|---|---|---|
| `exceptions` | 797 | servers 14, routing 3, six others 1 each; tests 36 | Every layer raises them, routing included; #1733 changes it |
| `audit` | 237 | servers 41, storage 5, top 2, admin 1; tests 25 | The attribution every Admin write records; the organizations record names it |
| `http` | 924 | servers 4, adapters 3; tests 37 | The outbound client of adapters, Admin probes and proxies. `adapters/__init__.py` imports every adapter, so `adapters/http.py` would load them all for the others |
| `extensions` | 48 | analytics 1, config 1, servers 1; tests 2 | The `BACKEND_EXTENSIONS` loader; the overlay's contract test imports it |
| `agent_access` | 80 | auth 1, servers 1; tests 3 | Documented extension API; the overlay imports it |
| `grants`, `grant_auth`, `model_catalog` | 200, 448, 120 | servers 2 and top 1; servers 4 and observability 1; servers 2. Tests 7, 7, 2 | Contract surfaces in AGENTS.md 6.6; a move is the cloud agent maintainers' call |
| `mcp_client` | 512 | servers 1; tests 1 | The playground's MCP client: one user, and no package it fits |

## 3. Phases

| Phase | Moves | Waits for | Also changes |
|---|---|---|---|
| 1 | `protocols/`: `openai_chat_serializer`, `request_limits`, `responses_translator`, `structured_output` | Nothing (below) | `ops/ci/pytest-file-durations.json`, and comments that name the old paths |
| 2 | `protocols/`: `stream`, `schemas`; `auth/`: `setup_state` | Phase 1 in a published release, so a deployment and the overlay's guards have run with an alias | provider-adapters.md, and the zh_CN entry of its `schemas.py` sentence; `serving.setup_state` in three test modules (section 5) |
| 3 | `spend/`: all five | The shared spend plan: its section 7 lands, or its owner agrees and the plan's paths change in the same pull request; #1625 merged or closed | architecture.md, accounting.md and their zh_CN catalogs; four `serving.spend_ledger.*` patch targets |
| 4 | `accounts/`, `api_schemas/` | The organizations work: release 2 (`0032_drop_legacy_orgs`) merged and the three records deleted as shipped; #1733 and #1625 merged or closed | The example extension's import; the user-tags.md link and its zh_CN entry |
| 5 | `models/` | AGENTS.md 6.6 changed in the same pull request, once the cloud agent's maintainers confirm nothing there names the paths; #1625 merged or closed | architecture.md and its zh_CN catalog |

Phases 3 to 5 are independent of each other; each starts when its own condition
holds. A phase is one pull request per target package. It moves the modules and
their tests with `git mv`, updates every reference in this repository, leaves an
alias at each old path, adds the old paths to the guard, and updates this
plan's status.

Phase 1 waits for nothing because nothing else holds these four: no record,
document or open pull request names them, the overlay and the extension API do
not, AGENTS.md section 6.6 does not, and 6 commits changed them this month, the
last on 2026-11-08. They import only `serving.utils` and `serving.stream`, so
the move pulls nothing else along and creates no cycle. `stream` and `schemas`
belong to the same package but wait for phase 2: the adapter guide shows
`from serving.stream import ...` to adapter authors, and names `schemas.py` in a
translated sentence.

## 4. Old import paths

Each old path stays a module whose only work is to make itself the new one:

```python
"""Moved to :mod:`serving.protocols.structured_output`; this old path is an alias of it.

See docs/agents/plans/2026-11-29-serving-module-layout.md.
"""

import sys

from serving.protocols import structured_output

sys.modules[__name__] = structured_output
```

The import system returns whatever `sys.modules` holds for the name once the
module has run, and sets it as the parent's attribute, so both paths reach one
module object. An alias always names the final path: a module that moves again
updates its earlier aliases instead of chaining them.

Checked on Python 3.11, 3.12 and 3.13, with either path imported first:
`import serving.old`, `import serving.old as m`, `from serving import old`,
`importlib.import_module`, private names, `mock.patch("serving.old.X")`,
`monkeypatch.setattr` with the string or the module, `importlib.reload`,
`typing.get_type_hints`, and pickles. A pickle records the new path; one that
names the old path loads in a fresh process.

A star re-export (`from new import *`) fails the patch check: it is a second
module object, so a patch through the old path changes the copy and not the code
that runs, and it has no private names. A meta-path finder in
`serving/__init__.py` would leave no file at the old path, so git would record
a plain rename. But it adds an import hook to every process, and
`module_from_spec` overwrites the module's `__spec__` with the old name's
(checked on 3.11 to 3.13), which the hook would have to restore. A file of a
few lines is simpler, and it tells a reader of the old path where the code
went.

What does differ:

- `__name__`, `__module__` and `inspect.getmodule` give the new path.
- A type checker or an IDE sees an alias as an empty module: the alias is made
  at run time. Nothing in this repository or the overlay type-checks; outside
  code that does should import the new path.
- Logger names follow `__name__`, so a moved module logs under its new name.
  The alert engine matches one logger by name
  (`serving.servers.middleware.request_log`); the example's full smoke matches
  the setup message, not its logger. Phase 1 renames one logger, from
  `serving.structured_output` to `serving.protocols.structured_output`.
  Nothing matches the old name, and its records keep their `event` keys.
- Once the old path is imported, `sys.modules` lists the module under both
  names. The two loops over `sys.modules` in view
  (`test_batch_targets_dispatch.py` and the overlay's `cloudflare_email.py`) act
  once per module object either way.
- `serving.<old>` is an attribute of the package only after the old path is
  imported, and `pkgutil.iter_modules` lists the alias.
- History: `git log --follow` reaches the old history, even with the alias in
  the same squashed commit, but `git blame` needs `-C`, and `git show -B -M`
  shows the move as a rename.

## 5. Patch targets and mocks

A phase moves every in-repository use to the new path: imports, string patch
targets, the modules handed to `patch.object` or `monkeypatch.setattr`, logger
names in `caplog` and `getLogger`, `sys.modules` keys, and comments.

- A patch where a name is used (`mock.patch("serving.servers.routers.completions.conform_reply")`)
  is not affected by moving the module the name came from.
- A string target through an old path still reaches the code while the alias
  exists, because it is the same module. Once the alias is gone, `mock.patch`
  and `monkeypatch.setattr` fail when they resolve the target: loudly. So does
  a name a scan derives from a file's path, such as the callers the
  registration-gate test lists by dotted name.
- Two kinds of old name fail silently instead: a fake put in `sys.modules`
  under an old key is never imported by code that names the new path, and a
  logger name stops matching. The guard therefore searches for the old names as
  text, not only as imports.

Phase 1 has no string target. Five patches take the module object: four of
`request_limits` (`test_batches_router.py`, `test_batch_console_prepare.py`) and
one of `structured_output`; their imports move. Later phases have strings:
`serving.spend_ledger.*` as a patch target four times, and `serving.setup_state`
as a logger name twice (`test_setup_state.py`), as a caller in the
registration-gate scan, and in a sample log line of the example's smoke test.

## 6. A removed old path, and when the aliases go

`tests/unit/serving/test_moved_modules.py` holds the table of old and new paths
and checks that:

- every old path imports, is the new module itself and passes a patch through
  to it, so deleting an alias while its row is there fails;
- an alias holds nothing but the alias, so no code grows back at the old path;
- nothing tracked names an old path, as an import or as text, except the
  aliases, this plan and the guard, so the aliases serve only code outside the
  repository;
- no module is added at the top of `serving`.

Outside the repository, the overlay's guards import its old paths against each
upstream pin before it deploys.

An alias may go when all three hold, in a pull request marked breaking whose
release notes name the paths:

1. nothing in this repository names the old path (the guard holds this from
   its phase on);
2. the overlay, on its default branch and at its pinned upstream, names none.
   Today it imports `serving.schemas_admin`, `serving.agent_access` and
   `serving.extensions` among the top-level modules, none of which phase 1
   moves;
3. the alias has been in a published release for 30 days. Releases are date
   tags with no compatibility promise, several a day, so the window is set
   here: a deployment's own extensions upgrade on their own schedule.

Removing an alias deletes its file and its row in the guard together, and
updates this plan's status. When the last alias of the last phase goes, this
plan is deleted (AGENTS.md section 8).
