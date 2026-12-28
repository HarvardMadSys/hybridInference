# Translating the Docs and the Console

The docs use Sphinx gettext catalogs and the console a JSON catalog; both fall
back to English and share the [terminology tables](#chinese-terminology).
Update translations in the change that edits their English.

## Translating the docs

Translations attach to paragraphs, so a partly translated page still builds.
Each page's catalog is `docs/locale/<language>/LC_MESSAGES/<guide>/<page>.po`,
such as `docs/locale/zh_CN/LC_MESSAGES/operator/routing.po`; the root
`docs/index.rst` and `docs/glossary.md` use `index.po` and `glossary.po`
directly under `LC_MESSAGES/`.

```bash
make docs-gettext                      # extract one catalog template per page
make docs-translate DOCS_LANG=zh_CN    # create or update that language's catalogs
# edit docs/locale/zh_CN/LC_MESSAGES/**/*.po -- fill in msgstr
make docs-lang DOCS_LANG=zh_CN         # build it and read the result
```

`make docs-translate` runs `make docs-gettext` (templates in `docs/gettext/`)
and merges into every `DOCS_LANG` catalog (default `zh_CN`), creating new
pages' catalogs and marking changed entries. `make docs-lang` builds into
`docs/build/html-<language>/` with warnings as errors.

```po
#: ../index.rst:4
msgid "HybridInference is an open-source LLM inference gateway."
msgstr "HybridInference 是一个开源的 LLM 推理网关。"
```

The English is the lookup key: after an edit, `make docs-translate` marks the
entry `#, fuzzy` and the page shows English until it's retranslated. Don't
write parallel `.zh.md` files, which go stale silently. Commit the `.po` files;
`docs/gettext/` is generated and git-ignored. Partial pages and languages are
fine.

### Traps in Chinese, Japanese and Korean

Each of these leaves the build green and the page wrong.

**A heading that starts with a number is dropped.** MyST re-parses a translated
title and reads `1. ` as a list marker, so Sphinx shows the English heading,
with no warning even under `-W`. Escape the period:

```po
msgstr "1\. 申请一个节点"
```

**In `index.rst`, inline markup that touches a CJK character doesn't parse.**
reStructuredText needs whitespace or certain punctuation before an opening `*`,
so `请求的*模型 id*` renders literal asterisks. Separate them with an escaped
space, written `\\ ` in the catalog:

```po
msgstr "客户端请求的\\ *模型 id*\\ ，与真正服务它的\\ *端点*\\ 是解耦的。"
```

Markdown needs no such escaping (CommonMark treats CJK characters as neither
whitespace nor punctuation), so `**模型 id**` between Chinese characters works.

**In Markdown, a closing `**` after a CJK full stop breaks** when a CJK
character follows it, so `**术语。**后文` leaves literal asterisks. Put the full
stop outside the bold: `**术语**。后文`.

**A stale `.mo` hides your edits.** Sphinx won't recompile a `.mo` newer than
its `.po`, so before any verification build run:

```bash
find docs/locale -name '*.mo' -delete
```

One more fails loudly: `make docs-translate` can add `python-format` to a
`no-python-format` entry (`≥ 5%` looks like a format string), which
`msgfmt -c` rejects. Delete the added `python-format`.

### Checking the docs

```bash
make docs-verify
```

CI's Docs Build job runs this: every language with warnings as errors, fresh
templates, local links, and `ops/ci/check_docs_translations.py`, which catches
pages silently back in English. It fails on:

- fuzzy entries, which Sphinx doesn't apply;
- missing catalogs, for a page added without `make docs-translate`;
- stale catalogs, where edited English matches no `msgid` (most common, and
  unmarked);
- block starts: a translation beginning with `1. `, `- `, `# ` or `> `, which
  re-parses as a list or heading and is dropped;
- structural divergence from the English in counts of `<code>`, `<strong>`,
  `<em>`, `<a>`, list items, tables or headings, or in inline-code literals or
  link targets. Keep each `msgstr`'s code spans, bold and links as in English.

### How the languages are published

`make docs` builds every language in `DOCS_LANGUAGES` (`docs/conf.py`, default
`en:English,zh_CN:简体中文`) in one `sphinx-build` run. The first is the root,
so `/operator/routing.html` keeps its URL and the translation is at
`/zh_CN/operator/routing.html`; a `build-finished` hook writes the others to
`docs/build/html/<code>/`. The list lives in `conf.py` because the hosting
project's build command can't set environment variables.
`DOCS_LANGUAGES="en:English"` builds English alone, without the sidebar
switcher.

## Translating the console

The console is in English and Chinese. Signed-in readers pick **Language** in
the account menu or **Account Settings**, saved in browser and account;
signed-out readers get the browser's last choice or preference. **Appearance**
is saved per browser only.

### Writing a console string

Every visible string goes through `t(slot, English)`:

```tsx
const t = useT();
<h2>{t('settings.language.title', 'Language')}</h2>
```

- Edit English at the call site; there's no English catalog.
- Name slots `<area>.<page or component>.<meaning>`, like `auth.login.title`.
- Translate whole sentences, inserting values with `fill()` from
  `@/lib/utils/interpolate` so languages can reorder them:
  `fill(t('chrome.account_menu.switched', 'Switched to {name}'), { name })`.
- Server components use `await requestTranslator()`
  (`@/lib/i18n/request.server`).
- Format dates and numbers with `useFormatter()` (`@/lib/i18n/useFormatter`),
  not `toLocaleString()`; amounts stay in US dollars.
- Pass literals (or a `cond ? 'a' : 'b'` of literals) for the catalog check.

### The catalog

`apps/frontend/src/lib/i18n/messages/zh-CN.json` maps each slot to its source
English and translation:

```json
"settings.language.title": { "source": "Language", "text": "语言" }
```

An entry applies only while its `source` matches the call site's English. A
slot used with different English in different places has one entry per string.
Only the active language's catalog reaches the browser.

```bash
cd apps/frontend
npm run i18n:check                                 # report every catalog
node scripts/i18n/check-catalogs.mjs --todo zh-CN  # what still needs translating
node scripts/i18n/check-catalogs.mjs --prune       # drop slots no code uses
```

`src/lib/i18n/catalog.test.ts` fails on malformed entries, mismatched
`{placeholders}`, and stale or orphaned entries in a shipped catalog, so
retranslate or prune in the change that edits the English. The Terms of
Service and sign-up research-consent statements are fully translated and
binding, and Chinese readers see only the Chinese, so their English never
changes without the translation.

### What stays in English

- Operator-only pages: administration (`/dashboard/admin`), first-run setup
  (`/setup`) and the API Playground (internal accounts, unless
  `playground_min_role` opens it to more). The admin layout has
  an English `LocaleProvider` with no catalog, `lang="en"` and `en-US` dates.
- Last-resort error screens (`global-error` and the app-wide boundary), which
  render outside the language provider.
- Gateway errors, model names and administrator Markdown (broadcasts, site
  updates).

## Chinese terminology

Use one Chinese rendering per term, defining new terms in the
[Glossary](../glossary.md) first. Terms the tables keep in English stay in English.

In the docs:

| English | Chinese |
|---|---|
| model id | 模型 id |
| alias | 别名 |
| model registry | 模型注册表 |
| route | 路由 |
| endpoint | 端点 |
| upstream | 上游 |
| weight | 权重 |
| fallback | 回退 |
| circuit breaker | 熔断器 |
| distribution | 发行版 |
| dry run | 试运行 |
| console | 控制台 |
| operational store | 运行数据存储 |
| setting | 设置项 |
| first-run setup | 首次运行设置 |
| setup code | 设置码 |
| provider, kind, adapter, router, overlay, manifest | provider、kind、adapter、router、overlay、manifest |

In the console:

| English | Chinese |
|---|---|
| Dashboard (the console) | 控制台 |
| Log in / Sign up | 登录 / 注册 |
| Usage | 用量 |
| Quota | 额度 |
| Docs Assistant | 文档助手 |
| Status (page) | 服务状态 |
| API key, token, model id, endpoint, Playground | unchanged |
