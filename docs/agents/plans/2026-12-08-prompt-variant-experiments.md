# Prompt variants: experiments that change the prompt

Status: in progress, tracked in issue #2027. Step 1 (the gateway) is
implemented in the change that adds this plan. Step 2 (openEval) is its own
pull request in openEval. Delete this plan once both have shipped and a
deployment has run a prompt experiment; the accepted design then lives in the
[experiments design](../specs/2026-12-06-experiments-design.md), section 8.1,
and the [research platform contract](../specs/2026-12-07-research-platform-contract-design.md).

Purpose: let an experiment, and a research experiment proposed through openEval
in particular, change the shadow's prompt (add "Be concise." to the system
prompt, say) and compare its answers with the user's. Today a variant can only
send the shadow to another engine. For what exists, see
[Experiments](../../developer/experiments.md) and
[Research Platform](../../developer/research-platform.md).

## 1. Decisions

- **A new kind, `prompt`**, as the experiments design anticipated (section 8:
  a kind that acts before replay, transforming the captured body). It is an
  engine target plus a change. A shadow must go somewhere, and the shadow is
  never handed the user's routers, so the change does not come without a
  target.
- **Only adding text.** The text goes at the start or the end of the system
  prompt, of the last user message, or of both. Replacing or deleting parts of
  a prompt, and changing request parameters (temperature, `max_tokens`), are
  not built. The `request` kind of section 8 remains for parameters.
- **The user's arm is the control.** Only the shadow's prompt changes. The
  comparison is the paired one experiments already make (completion tokens,
  answer length, latency, TTFT, cost, identical answers, finish reasons). The
  summary and the samples do not change shape.
- **The change is applied in the shadow's own task,** to its own parse of the
  captured bytes, after the legacy completions rewrite. At the copy point, the
  change is computed only to size the shadow's prompt for the target's context
  window. That computation copies the few containers it changes and mutates
  nothing.
- **Every shadow carries exactly the configured change.** A sample whose
  request has no place for it (no user message, or a prompt of an unexpected
  shape) is declined as `prompt_not_editable`. It is not run with part of the
  change.
- **Research keeps the research policy,** for both kinds and with no new rule.
  The instruction is the researcher's own text, so openEval may read it back.
  The administrator who starts the experiment reads it first (section 4).

## 2. The kind

Stored, and in the Admin API, as:

```json
{"kind": "prompt",
 "target": {"mode": "route", "model": "m", "route_id": "r"},
 "system": {"at": "end", "text": "Be concise."},
 "user": null}
```

`system` and `user` are each null or `{"at": "start" | "end", "text"}`. At
least one is set. A text is 1 to 2,000 characters and not only whitespace.

| API | `system` adds to | `user` adds to |
|---|---|---|
| chat, `/completion` | the leading `system`/`developer` messages: `start` the first, `end` the last; a new first `system` message when there is none | the last `user` message |
| `/v1/completions` | as chat, after the prompt becomes one user message | that message |
| Responses | `instructions`, set when empty | `input` when it is a string, else the last `user` message item |
| Messages | `system`, set when empty | the last `user` turn not made only of `tool_result` blocks; `start` goes after those blocks, which must come first |

A string is joined to the text by a blank line. Content made of parts gets the
text as a part of its own: `text`, or `input_text` for Responses. On every API
the last user message is the last one a person wrote: answers to tool calls
are passed over, so a run of tool calls keeps the change where it was and one
variant is the same intervention whatever API a request came through.

Checks (`PromptVariant.check`): the target rules of an engine variant, with one
difference. A route target on the source model may leave out the `route_id`
(a weighted pick among its live routes). For an engine variant that would be
an A/A test, but here the prompt differs. Those routes serve users, so the
experiment also needs `allow_shared_capacity`. A router target must still be
another model.

## 3. Changes

### Step 1: the gateway (this repository)

| Where | What |
|---|---|
| `serving/config/experiments.py` | `PromptEdit`, `PromptVariant` (decode, encode, check, surfaces) in `VARIANT_KINDS`; `MAX_PROMPT_EDIT_CHARS` |
| `serving/experiments/prompts.py` (new) | `change_prompt`, `change_messages`, `PromptNotEditable`: pure, non-mutating, one function per API shape |
| `serving/experiments/variants.py` | `check_variant` and `plan_engine` take either kind (anything with an engine target) |
| `serving/experiments/runner.py` | the shadow's needs from its changed prompt; the `prompt_not_editable` decline; the change handed to the shadow |
| `serving/experiments/shadow.py` | `ShadowRequest.prompt`; `replay` applies it after parsing |
| `serving/experiments/research_policy.py` | the target rule reads `variant.target` of either kind |
| `serving/schemas_admin.py`, `servers/routers/experiment_control.py` | `ExperimentVariantSpec`: kind `prompt`, `system`, `user`; mapping both ways |
| `servers/routers/research_schemas.py`, `research.py` | the request's optional `prompt`; the view's `variant_kind` and `prompt` |
| `apps/frontend` (Admin → Experiments) | the *Prompt* kind in the editor with the two edits; the change shown in the table; labels for the kind and the decline |
| Docs | `developer/experiments.md`, `developer/research-platform.md`, both specs |

Tests:

- the kind's decode, encode and checks, refusals included, and its widening;
- `change_prompt` on every API shape, with the declines, and with the inputs
  left unchanged;
- the runner: needs from the changed prompt, the decline, and a shadow whose
  replayed body carries the change while the user's handler sees the original;
- replay on each API, through the shadow tests' fake executions;
- the research policy for both kinds;
- the research API: a `prompt` proposal saved as a prompt variant and read
  back, and the pinned field sets;
- Admin save and describe;
- the console editor, the table and the labels.

### Step 2: openEval (its own pull request)

The proposal form gets an optional section, *Change the prompt*: two texts,
each with its place, sent as `prompt`. The experiment page shows the change.
The samples show each arm's prompt tokens. The fake gateway stores and
projects `variant_kind` and `prompt`. `scripts/live_check.py` proposes an
experiment with a prompt change and asserts what the researcher's endpoint
receives (section 5). The openEval design (sections 1, 4, 6) records the
change.

## 4. Privacy

A researcher's instruction could make the target's measurements depend on what
a prompt says. "Answer in one word if the message is about health" would make
answer length a signal of the prompt's topic. The research contract's threat
table records this:

- the administrator who starts the experiment reads the instruction, which
  Admin shows on the experiment and the audit row of every save records;
- the instruction cannot change while the experiment runs: openEval cannot
  replace a running experiment, and an Admin change is a widening that asks for
  confirmation;
- the text is at most 2,000 characters;
- the timeout, the caps and the daily budget bound what the target generates;
- with a researcher's own endpoint as the target, the change adds nothing,
  since that endpoint receives the prompts under the agreement anyway.

Not built, and listed as an open question: refusing prompt changes on routes
the operator runs (openEval's lab targets), or holding back the per-sample
measurements of prompt experiments.

## 5. Verification

- `make test` and the console's tests.
- openEval's `make live-check GATEWAY_REPO=<this checkout>`, extended in step 2
  with a prompt change. It proposes an experiment that appends an instruction
  to the user message, starts it as an administrator, and sends traffic from a
  consenting and a non-consenting user. It asserts that the researcher's fake
  endpoint received each consenting prompt with the instruction appended, that
  production received every prompt unchanged, and that the results read back.
- Review follow-ups: tool loops on chat, Responses and Messages leave the
  change on the person's message; a fault in making the change is counted
  apart (`prompt_change_failed`); the editor counts the limit in code points;
  the developer guide says how prompt caching can bias latency and cost. A
  summary comparison of each arm's cache reads is left for its own change: it
  reaches the research API and openEval.

## 6. Compatibility

There is no schema change and no new setting. An older release reads a
`prompt` row as unreadable and never runs it. A rollback therefore stops prompt
experiments, and Admin lists them for deletion. An older gateway refuses the
research API's `prompt` field (`422`), so upgrade the gateway before openEval.
