# Usage Insights

Basic usage counts, tokens, costs and errors remain available without a model. An administrator can analyze the text of stored requests only when a distribution installs an analysis report. The distribution selects the sample, prompt and engine and supplies its own console panel.

## External agents

The optional bridge reads `url` and `token` files from `USAGE_INSIGHTS_AGENTS_DIR`. `USAGE_INSIGHTS_AGENTS_URL` and `USAGE_INSIGHTS_AGENTS_TOKEN` override the respective files. There is no default directory. The distribution installs the host tools and decides whether any user text may leave the gateway.

## Upgrading

Install the [report extension](../developer/backend-extensions.md#site-reports) and its matching console before relying on the old settings. Restarting without the report removes the analysis and sampling routes. It preserves saved settings and the stored key. Check [User portraits](user-portraits.md) separately, since a scheduled report can use the same engine.
