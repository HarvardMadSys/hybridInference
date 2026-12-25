# Research Platform

An external platform can propose [experiments](experiments.md) through a distribution extension. The distribution implements proposals, the fields returned to researchers and any sign-in integration. The gateway checks the platform credential and leaves starting an experiment to an administrator.

## Enabling access

Install the [platform router](../developer/backend-extensions.md#site-reports) in the distribution extension.

Register a [consent policy](../developer/backend-extensions.md#consent-policy). Review the target, permitted traffic and data use terms before approving a proposal. A remote target can see the original prompts.

Configure the platform's own callback URLs if its [identity client](../developer/backend-extensions.md#additional-identity-clients) requires them. Restart the gateway.

## The credential

The gateway mounts the registered routes under `/internal/research`. Set `RESEARCH_PLATFORM_CREDENTIALS` to a JSON list of entries with `id`, `sha256` and `expires_at`. Each entry stores the SHA-256 digest of a separate platform token and its expiry in UTC. Rotate by adding a new entry, switching the caller and removing the old entry. An administrator credential does not grant platform access.

If the stored credential list cannot be parsed, the gateway refuses all tokens with `503` (`research_auth_unavailable`), even if the environment contains a valid list.

## Existing experiments

The `oe-` prefix remains reserved for existing research records. The gateway enforces consent filtering, an explicit route, a daily request cap, lowest priority, separate capacity and no stored request or response text. Without the platform router, an old running row cannot copy traffic and a start request returns `409`. Stop the experiments before removing the extension if they must stay stopped when it returns.
