# Automation score (human vs. script)

The automation score estimates, from `0.0` to `1.0`, how much of a user's API traffic comes from scripts (high: scripts, batch jobs, cron) rather than a person working in a chat UI or driving a coding agent such as Claude Code (low). It's a triage heuristic, not proof: read it with its `confidence` and per-signal breakdown.

```{note}
The score reads the user's `api_logs` rows: request times, prompt sizes, client, and precomputed statistics of the newest user message (see signal 7). Only the admin endpoints and the operator CLI compute it; no user-facing route exposes it. If you run it on real traffic, say so in your privacy policy, and use a score as input to a human decision, not as grounds for automated enforcement.
```

## Inputs

The window is the last 30 days by default (`days` 1 to 90 on the admin endpoints), and only rows with a `user_id` count. Per user, the score gathers:

- `N`, the request count, and `n_chat`, rows with `num_user_turns IS NOT NULL` (chat requests);
- one-shot requests (`num_user_turns = 1`) and the p90 of `num_user_turns`;
- rows with `num_tool_calls` set and `> 0`;
- quartiles of positive `prompt_tokens`, and `n_sz`, the rows with `prompt_tokens > 0`;
- `agent_share`, the share of requests with a coding-agent opener (`metadata->>'agent'`);
- a request-weighted breakdown of `metadata->>'user_agent'`;
- a UTC hour-of-day histogram and the quartiles of gaps between requests.

## The signals

Each signal turns a metric into a sub-score in `[0, 1]`, high meaning automated. Two supporting signals keep a person driving a busy coding agent from looking like a script.

| Signal | Axis | Default weight | Available when |
|---|---|---|---|
| `turn_pattern` | user turns | 0.24 | `n_chat ≥ 5` |
| `prompt_size_dispersion` | total prompt size | 0.17 | `n_sz ≥ 8` and median > 0 |
| `user_message_shape` | user-message size & entropy | 0.15 | ≥ 1 part below |
| `client_tool_prior` | user-agent | 0.16 | always (≥ 1 request) |
| `daily_activity_shape` | daily activity | 0.27 | ≥ 1 timing part below |
| `tool_call_human_tell` | (support) | 0.08 | `n_chat ≥ 5` and some tool use |
| `agent_opener_override` | (support) | 0.08 | `agent_share ≥ 0.05` |

A signal without enough data is dropped rather than counted as `0` (which would pull toward human), and the score divides by the weight available. The weights total `1.15`.

### 1. `turn_pattern`: user turns

An interactive session resends a growing history, so `num_user_turns` climbs `1, 2, 3, …`; a script sends `1` almost every time.

```text
f1          = one_shot_chat_requests / n_chat          # fraction stuck at 1 user turn
depth_factor = 0.5 if p90(num_user_turns) >= 3 else 1.0
sub          = clamp01(f1 * depth_factor)
```

`depth_factor` halves the sub-score for users who also hold deep threads.

### 2. `prompt_size_dispersion`: turn length

Templates produce near-constant sizes; people range from one-word follow-ups to long pastes. The signal uses the spread (IQR / median) of `prompt_tokens`, the whole request input, which ignores scale and outliers:

```text
rcv = (p75 - p25) / median        # over positive prompt_tokens
sub = clamp01(1 - rcv / 0.5)      # rcv >= 0.5 -> 0 (human-varied); rcv = 0 -> 1 (templated)
```

### 3. `client_tool_prior`: user-agent

The User-Agent is easy to fake, so it weighs little. Each request's User-Agent maps to a client class:

| Client class | Examples | Value |
|---|---|---|
| Interactive / coding agent | `claude-code`, `cline`, `cursor`, `codex`, `browser` | `0.10` |
| Ambiguous SDK | `openai-python`, `openai-node`, `anthropic-python`/`-sdk` | `0.50` |
| Raw HTTP library / API tool | `python-requests`, `httpx`, `aiohttp`, `curl`, `wget`, `okhttp`, `axios`, `go-http`, `postman`, … | `0.85` |
| Unknown (recognized leading token) | `myagent/1.0` | `0.60` |
| Absent / unrecognized UA | — | `0.70` |

```text
ua_base = request-weighted mean of the per-request class values
sub     = clamp01(ua_base * (1 - 0.85 * min(agent_share, 1)))
```

SDKs are neutral because chat UIs use them too. The `agent_share` term lets a coding-agent opener (signal 6) pull toward human even behind a script-like User-Agent.

### 4. `daily_activity_shape`: daily activity

Daily activity is the hardest behavior to fake at scale. Up to four parts, re-normalized over those with enough data:

| Part | Weight | Formula | Floor |
|---|---|---|---|
| Hour coverage | 0.20 | `clamp01((coverage - 0.5) / 0.5)`, `coverage = distinct active UTC hours / 24` | `N ≥ 10` |
| Hour entropy | 0.20 | `clamp01((Hnorm - 0.5) / (0.92 - 0.5))`, `Hnorm = ShannonEntropy(hours) / log2(24)` | `N ≥ 10` |
| Nightly rest gap | 0.30 | `clamp01(1 - max_quiet_gap_hours / 6)` | `N ≥ 10` |
| Inter-arrival regularity | 0.30 | `clamp01(1 - gap_rcv / 1.0)`, `gap_rcv = (p75 - p25) / median` of gaps | `≥ 3 gaps` |

`max_quiet_gap_hours` is the longest run of inactive clock hours, wrapping past midnight: sleep pushes it toward 0, round-the-clock work toward 1. Hours are bucketed in UTC, but most of the weight is on parts that don't depend on time zone.

### 5. `tool_call_human_tell`: supporting

Tool use (`num_tool_calls > 0`, from OpenAI `tool_calls` or Anthropic `tool_use` blocks) is typical of a person-driven coding loop. The signal only pulls toward human, and is dropped when there are no tool calls.

```text
sub = clamp01(0.5 - toolcall_share)   # share>=0.5 -> 0 (strongly human); share~0 -> ~0.5 (neutral)
```

### 6. `agent_opener_override`: supporting

`metadata->>'agent'` is a coding-agent identity parsed from the system-prompt opener (`"You are Claude Code, …"`), strong evidence of a person. It applies when the opener is on at least 5% of requests, and only pulls toward human:

```text
sub = clamp01(0.15 - agent_share)     # opener pervasive -> ~0 (human)
```

It also drives the hard human clamp in [Combining the signals](#combining-the-signals).

### 7. `user_message_shape`: the user's own messages

At logging time, `user_message_stats` stores three columns for the newest user message: length in characters, Shannon character entropy (bits per character), and a 64-bit hash of the stripped text. The score reads these, never the prompt:

| Part | Weight | Formula | Floor |
|---|---|---|---|
| Size dispersion | 0.40 | `clamp01(1 - size_rcv / 0.5)`, `size_rcv = (p75 - p25)/median` of `last_user_msg_chars` | `≥ 8 sized msgs` |
| Per-message entropy | 0.25 | `clamp01(1 - mean_entropy / 4.0)` (natural language ≈ 4 bits/char) | `≥ 5 msgs` |
| Cross-message repetition | 0.35 | `clamp01((1 - distinct_ratio) / 0.5)`, `distinct_ratio = distinct(hash)/count` | `≥ 8 hashed msgs` |

Templates send near-constant lengths, low-entropy payloads and repeats; people vary all three. Requests logged before these columns existed have none, so such users lack this signal and get slightly lower `confidence`.

## Combining the signals

```text
A          = signals available for this user
weight_sum = sum(weight_i for i in A)
raw        = sum(sub_i * weight_i for i in A) / weight_sum      # re-normalized blend

# Hard human clamp: a high-volume coding-agent user with a real nightly rest gap
# can never be branded above "mixed" on volume alone.
if agent_share >= 0.3 and rest_gap_part_available and rest_gap_score < 0.5:
    raw = min(raw, 0.5)

# Confidence shrinkage toward the neutral 0.5 prior for low-volume users.
alpha = N / (N + 30)
score = clamp01(alpha * raw + (1 - alpha) * 0.5)

# coverage = available weight / total signal weight, so confidence stays in [0,1].
confidence = alpha * (weight_sum / TOTAL_WEIGHT)
```

- A user who sends only embeddings is still scored on user-agent and daily activity.
- Shrinkage pulls low-traffic users toward `0.5`: data and prior weigh the same at `N = 30`, and at `N = 5` (`alpha ≈ 0.14`) the score moves about 86% of the way to `0.5`.
- Users with fewer than 5 requests are flagged `insufficient_data`.

## Bands

Each advisory band includes its lower bound:

| Band | Range |
|---|---|
| `likely_human` | `0.00 ≤ s < 0.35` |
| `mixed_or_uncertain` | `0.35 ≤ s < 0.60` |
| `likely_automated` | `0.60 ≤ s < 0.80` |
| `scripted_batch` | `0.80 ≤ s ≤ 1.00` |

## Caveats

- Any one signal can be faked, which is why behavior outweighs the user-agent.
- Accounts used across time zones show inflated hour coverage; shared accounts score as mixed.
- The score ignores roles, and `internal` and `admin` accounts may run automation legitimately. Exclude them from any enforcement.

## Reproducing it from the CLI

```bash
# rank the most script-like users in the last 30 days
python ops/db/analysis/user_automation_score.py --min-requests 20

# full per-signal breakdown for one user
python ops/db/analysis/user_automation_score.py --email user@example.com
```

## Code map

The admin endpoints are `GET /admin/users/{user_id}/automation-score` and `GET /admin/users/automation-scores`, behind a per-user button and an "Automation" column in the Users tab. The scoring and SQL live in `apps/backend/serving/analytics/automation_score.py`.
