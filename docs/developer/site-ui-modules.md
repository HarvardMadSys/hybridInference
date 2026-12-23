# Site UI Modules

A Site UI module is a small tree of React components that replaces a
distribution's public pages (the landing page, the frame around the account
pages, the legal page), compiled into the frontend image beside the shared
application, which still provides the console and the session. If
configuration and branding are enough, see
[Distribution customization](../operator/distribution-customization.md).

```text
hybridinference @ C
  ├── neutral backend image
  └── generic Next.js frontend
        + distribution UI module @ U   →  the distribution's own frontend image
```

Pin both `C` (upstream) and `U` (the distribution's UI) for a release. The
module is never swapped at runtime, so changing its components, stylesheet or
wording needs a new frontend image; runtime branding it reads still changes
live.

## What a module can and cannot change

| The module owns | The shared application keeps |
|---|---|
| the home page, if it exports one | dashboard, chat, admin, team and authorize pages, and the `/agents` proxy integration |
| the frame around the account pages, and where each field's parts go | the account forms, their fields, validation and submit calls |
| the legal text and the sign-up confirmations, if it ships its own | the consent step, the consent flags sign-up sends, and the terms anchors the account pages link to |
| its own wording for the account pages | the schemas, error codes, session handling and redirect rules |
| the public pages' titles, and the language of the pages it renders | every console page's title and language |
| its own stylesheet and design assets | the runtime branding document and `/site-config` |

A module changes how the public pages look and read, never who gets in. Sign-in,
the registration gate, email verification, permissions, the session store,
the proxy rules and the accessibility behavior of `AuthField`, `AuthNotice` and
`AuthLoading` stay shared. A new route such as `/pricing`, a console redesign
or a new authentication method is an application change.

The host facade (interfaces in `apps/frontend/src/site-ui/contract.ts`,
imports in `apps/frontend/src/site-ui/host.ts`) gives a module the public site
configuration, resolved branding, enough session state to choose a sign-in or
console link, and presentation types and helpers. It has no login, logout,
token or other authentication operation.

## What a module may import

A module may import `@site-ui/host`, `react`, `react/*`, `react-dom`, `next`,
`next/*` and its own files. Anything else, `@/...` in particular, fails the
build. The build checks each import by the real path webpack resolves it to, in
every compilation, so these fail too:

- a relative path or a symlink that leads out of the module;
- a framework subpath that walks back out, such as `next/../../src/site-ui/routes`;
- a stylesheet `@import` or `url()` that leaves the module;
- a computed import (`require.context`, `import.meta.webpackContext` or an
  `import()` of a template literal) over a directory outside the module;
- a `data:` or `file:` URI, or a Node.js built-in;
- an inline loader other than Next.js's own, such as `!!raw-loader!./notes.txt`;
- anything in a `node_modules` directory inside the module. Dependencies come
  from the application's lockfile, and staging does not copy that directory.

A source check lists all such problems at once when a module is staged and
before every build, type check and test run. Files under `test/`, `tests/`,
`__tests__/` or `__mocks__/`, and `vitest`, `jest` or `playwright`
configuration, are exempt unless production code imports them. Every symlink
must resolve inside the module.

## A module is a directory

```
my-ui/
  manifest.json     identity: id, site_ui_api, locale
  client.tsx        the components (required)
  server.ts         required entry; optional locale and metaMessages
  styles.css        the module's stylesheet (required, may be empty)
  public/           assets, under public/site-assets/<id>/
  ...               the module's own components, however it likes
```

The root layout loads `styles.css` on every page after the application's
stylesheet, so a module rule beats an application rule of equal specificity;
don't import it yourself. `server.ts` may be just `export {};` (see
[Document language and page titles](#document-language-and-page-titles)).
`client.tsx` exports:

| Export | Required | What it means |
|---|---|---|
| `descriptor` | yes | A named literal `{ siteUiApi, id, locale }`; all three values must match `site_ui_api`, `id` and `locale` in the manifest. |
| `Landing` | no | Rendered at `/`. Supplying one replaces the console's home page. |
| `AuthFrame` | no | The frame around `/login`, `/signup`, `/forgot-password`, `/reset-password`, `/verify-email`. |
| `fieldLayout` | no | Where each account field's label, control, hint, error and action go. |
| `TermsFrame` | all three or none | The page around the module's legal text at `/terms`. |
| `TermsContent` | all three or none | The module's legal text, at `/terms` and in the sign-up consent step. |
| `consentItems` | all three or none | What the sign-up consent step asks a visitor to confirm: a non-empty list of `{ id, label, description? }`. |
| `authAppearance` | no | Deprecated class-map compatibility for the shared forms, supported throughout API v1. |
| `authMessages` | no | The deployment's wording for the account pages. |

Named exports only: a default export from `client.tsx` fails the build, as does
a second file for the same entry (`client.js` beside `client.tsx`).
`Landing: null` keeps the console's home page, and without `AuthFrame` the
account pages sit in the console's container.

`npm run type-check` and `next build` check `client.tsx` against
`SiteUiClientModule` and `server.ts` against `SiteUiServerModule`, naming the
export on a wrong type, a partial legal set or an empty `consentItems`. At
load, the host rechecks what a cast or `any` hides (a component export that
isn't a component, a partial legal set, `consentItems` that is empty, repeats
an id or lacks an id or label) and refuses the module.

**`next build` does not load the module.** Pages render on demand, so a mistake
only the load-time check sees builds cleanly, then fails the first request and
returns HTTP 500 on every page after that. Smoke-test each image before release
(see [Testing a module](#testing-a-module)).

**A frame draws the whole page.** `AuthFrame` and `TermsFrame` render their own
header, `<main>` and footer; the host adds none. `AuthFrame` must render the
shared form it receives as `children` and keep any `topbar` and `legal` nodes.
Its headings and page identifier let one frame serve all five account routes.

A module without the legal set keeps the console's terms and confirmations: age
and the terms, plus, with `signup_research_consent` on, the research version of
the terms with research participation and data sharing. A module with it gets
its `TermsContent` rendered wherever a visitor meets the terms, so they accept
exactly what the site publishes:

- at `/terms`, as the `children` of `TermsFrame` (`headingLevel` 2, `compact`
  false);
- in the sign-up consent step's scrolling box (`headingLevel` 3, `compact`
  true), where the module's `consentItems` replace the console's
  confirmations.

`TermsContent` renders only the legal body (sections and any preamble, such as a
date); the frame owns the page heading. Give each section its `terms-s` anchor:
the account pages link privacy to `/terms#terms-s5`.

Type `consentItems` as `ConsentItems` (a plain `ConsentItem[]` doesn't promise
one item and fails the type check), with unique `id`s. Items unlock once the
visitor has read the terms to the end, and sign-up sends `accepted_tos` only
when every item is checked. With `signup_research_consent` on, the checked
items also count as research consent: sign-up sends `research_consent`, the
gateway requires it, and the console asks an account that hasn't consented for
the same items at its next sign-in, so the module's terms must then ask for
research participation and data sharing.

`authMessages` changes wording, never validation or required fields. The host
keeps only string values for keys in `AUTH_MESSAGE_KEYS`, so console-page
wording (`auth.authorize.*`, `chat.*`) has no effect, and missing keys keep the
defaults. Keep interpolation variables when you reword. The login method
selector uses `auth.login.method_label`, `auth.login.password_method` and
`auth.login.sms_method`; sign-up's email or phone choice uses
`auth.phone.method_label`, `auth.phone.email_method` and
`auth.phone.phone_method`. Write them in the module's language (the
descriptor's `locale`, or English if empty): they apply only to pages in that
language, and other readers get the console's own
[translation](translations.md#translating-the-console).

## Document language and page titles

The server entry's optional `locale` sets `<html lang>` on the routes the
module renders:

- `/`, when it exports `Landing`;
- the five account pages, when it exports `AuthFrame`;
- `/terms`, when it exports the legal set.

Other routes, and all of them when `locale` is empty or omitted, use the
reader's console language: English unless the reader or browser asks for
another shipped language. The attribute follows client-side navigation.

The optional `metaMessages` sets the seven public routes' titles and
descriptions, with keys `meta.<page>.title` and `meta.<page>.description` for
`<page>` in `home`, `login`, `signup`, `forgot`, `reset`, `verify` and `terms`
(`META_MESSAGE_KEYS` in `contract.ts`), filtered like `authMessages`.

- `meta.home.title` is the whole document title. Other titles show as
  `<title> | <site name>`.
- Values may use `{app_name}`.
- Whichever routes the module renders, a page it doesn't word keeps its
  default. Account pages have the console's title, such as "Log In", in the
  reader's console language, so a module with a fixed `locale` and its own
  account pages should word their titles. `/terms` has "Terms of Service", and
  `/` has the site's title. Descriptions are the site's, except on `/terms`.
- Console pages keep the console's own titles, in the reader's console language
  (Admin's are in English), and icons come from runtime branding.

## Building an image with a module

The official frontend Dockerfile takes the module as a Buildx named context:

```bash
# The neutral image. The command is unchanged, and needs no new arguments.
docker build -f deploy/docker/Dockerfile.frontend -t local/frontend .

# A module from this repository, for development and for the public example.
docker buildx build -f deploy/docker/Dockerfile.frontend \
  --build-context site-ui=./distributions/example/frontend/site-ui \
  --build-arg SITE_UI_API=1 \
  --load -t local/frontend:example .

# A distribution's own repository, at a pinned commit.
docker buildx build -f deploy/docker/Dockerfile.frontend \
  --build-context "site-ui=<UI_REPOSITORY>#<U>:frontend" \
  --build-arg SITE_UI_SUBDIR=site-ui \
  --build-arg SITE_UI_API=1 \
  --tag "<FRONTEND_IMAGE>" --push "<CORE_REPOSITORY>#<C>"
```

| Input | Default | Meaning |
|---|---|---|
| `site-ui` context | the built-in marker | no external module; the neutral UI |
| `SITE_UI_SUBDIR` | `.` | the module's directory inside the context |
| `SITE_UI_API` | unset | required with an external module; must be `1` |

A distribution can pass its whole `frontend/` tree as the context with
`SITE_UI_SUBDIR=site-ui`, keeping the module and its build inputs in one pinned
tree. The build never quietly falls back to the neutral UI; these fail:

- an external context without a module;
- `SITE_UI_API`, or a `SITE_UI_SUBDIR` other than `.`, without
  `--build-context site-ui=...`;
- a module that declares a `SITE_UI_API` revision this checkout doesn't
  implement (the resolver refuses it).

### Local development

To stage a module locally without Docker, start a gateway first (every page
reads its `/site-config`) and set `BACKEND_INTERNAL_URL` if it isn't at
`http://backend:8080`:

```bash
cd apps/frontend
node scripts/site-ui/prepare-module.mjs prepare \
  --app . --context ../../distributions/example/frontend/site-ui \
  --subdir . --into src/site-ui/external --api 1
SITE_UI_DIR="$PWD/src/site-ui/external" SITE_UI_API=1 \
  SITE_ASSETS_DIR="$PWD/src/site-ui/external/public/site-assets" npm run dev
# For build or type-check, pass the same module selection variables.
```

Staging empties `--into`, so it must be a dedicated directory that doesn't
overlap `--context` and isn't or doesn't contain `--app`. Staging doesn't
select the module for later commands, so pass the variables to each. To skip
staging, point at the module directly:

```bash
SITE_UI_DIR=/path/to/my-ui SITE_UI_API=1 \
  SITE_ASSETS_DIR=/path/to/my-ui/public/site-assets npm run dev
```

A relative `SITE_UI_DIR` resolves against `apps/frontend`; Tailwind scans the
module's directory as well as `src/`. `SITE_ASSETS_DIR` serves the module's
assets in development (an image packages them). For the neutral UI again, stop
the server and run:

```bash
env -u SITE_UI_DIR -u SITE_UI_API -u SITE_ASSETS_DIR npm run dev
```

The resolver writes `src/site-ui/active/` and `tsconfig.generated.json` so the
bundler, type checker and test runner share one selection; don't edit them.
Type checking reaches module code only through its entries' imports, and the
application lints none of it, so the distribution's repository must check the
module's tests and tooling. Reference an unimported declaration file (one with
an ambient `declare module`, say) from an entry with
`/// <reference path="./types.d.ts" />`.

## Assets

Put a module's images in `public/site-assets/<module-id>/`. The image build
packages them in `site-assets/<module-id>/` next to the standalone server, not
in `public/`, which Next.js would serve before the `/site-assets` route. The
build fails on:

- an asset outside the module's own id;
- an asset at a path the application already ships;
- a bundle that still has files under `public/site-assets/<module-id>/`.

`/site-assets/*` serves image files only (AVIF, GIF, ICO, JPEG, PNG, SVG and
WebP, up to 20 MB), with a five-minute revalidating cache policy and
`nosniff`, and sandboxes an SVG with a `Content-Security-Policy` header. Test
an asset by its URL, not the file.

The route reads `SITE_ASSETS_DIR` first and the image's copy second, file by
file, so a mounted branding directory overrides the module's files and a
deployment that mounts nothing still serves a complete site.
`SITE_ASSETS_DIR` must be an absolute path readable by the console's uid 1000
(`0755` directories and `0644` files are enough); an unreadable file counts as
missing. Relative symlinks are copied as links and work inside the module, but
the route won't serve a link whose target is outside its directory.

Under every page's `Content-Security-Policy`
(`apps/frontend/src/lib/security/contentSecurityPolicy.ts`), module markup runs
no inline `<script>` or script from another host, loads stylesheets and fonts
from the console's origin, and loads images from `/site-assets` or over HTTPS.
Anything more needs a policy change.

## Styling the shared forms

The shared account forms render their own markup and default styling. Style
them through `data-auth` attributes and rearrange them with `fieldLayout`.

| Attribute | On |
|---|---|
| `data-auth="form"` | the body of an account page: its `<form>`, or the box a result or the sign-up consent step sits in |
| `data-auth="field"` | each field's wrapper |
| `data-auth="label"` / `"control"` | the label, and each input or textarea |
| `data-auth="hint"` / `"error"` | the hint and the error paragraph |
| `data-auth="notice"` | an info, error or success notice; a button inside one is `[data-auth="notice"] button` |
| `data-auth="submit"` | the page's primary button, or the link that stands in for it |
| `data-auth="field-action"` | the wrapper around a field's own action, such as the forgot-password link |
| `data-auth="secondary-actions"` | alternative actions, including the method selector and links on `/verify-email` |
| `data-auth="consent"` | each sign-up confirmation: the label holding its checkbox and sentence |
| `data-auth="consent-section"` | each section of the sign-up consent step |
| `data-auth="loading"` | the resolving-session region |

For states, select on `aria-invalid`, `disabled`, `aria-busy`,
`data-auth-error` and `data-auth-tone`. The login and sign-up method group has
`data-auth-method-selector`, its buttons marking the selected method with
`aria-pressed`. These attributes are contract: added, never repurposed.

`fieldLayout` receives the shared control, hint, error and action nodes, plus
the label text and `htmlFor` id. It must render every node, associate the label
with that id, and keep the `data-auth="field"` and `data-auth="label"` hooks.
The control already has `aria-describedby` for the hint (`<id>-hint`) and error
(`<id>-error`), and `aria-invalid="true"` while the error shows, so any
arrangement that renders every node stays accessible. The field action may sit
after the control (the neutral layout) or beside the label.

The deprecated `authAppearance` class map (class names only) lasts as long as
API v1 and goes only in a later API revision, with a migration guide. Style new
work with `data-auth` and state selectors.

**A module's CSS may affect only the pages it owns.** A rule on `body`, `:root`
or a bare element selector restyles the console too, and no check catches it.
Scope every rule under a root class on the module's own shell.

## When a module component fails

A throwing module component (`Landing`, `AuthFrame`, `fieldLayout`,
`TermsFrame` or `TermsContent`) takes down only its own page. The route error
page (`app/error.tsx`) shows a neutral message and a **Try again** button inside
the console's header and footer, and never falls back to the console's terms or
confirmations. React renders no error boundary on the server, so the first
response is still an error (HTTP 500, or HTTP 200 with a loading state on
`/login`, `/reset-password` and `/verify-email`): a status code alone doesn't
prove a page works. A module that fails its load-time check takes down every
page, because the root layout loads it.

## Compatibility

- Adding a module doesn't change the console's pages, schemas or session
  handling.
- Removing an optional export is safe: without `Landing`, the console's home
  page comes back. The legal set is removed whole; dropping only one of its
  exports fails the type check.
- Renaming or removing an export, changing a prop's meaning, repurposing a
  `data-auth` value, or renaming a key in `authMessages` or `metaMessages` (or
  changing its interpolation variables) is a breaking change and needs a new
  API revision. Adding an optional key or attribute is compatible.

## Testing a module

These checks run against the built-in neutral module and the public example.
For your own module, pass the same module selection variables as in local
development:

```bash
cd apps/frontend
npm run lint
npm run type-check
npm test
```

Then check by hand the shared forms' normal, invalid, loading and keyboard
states, every public page your module supplies, and the console for style
leakage. Finally smoke-test the built image behind a gateway, requesting `/`,
the five account pages and `/terms`; the load-time check first runs here.

From the repository root, build the neutral image and the public example the
same way (needs Docker and network access):

```bash
docker buildx build -f deploy/docker/Dockerfile.frontend \
  --load -t local/frontend:neutral .
docker buildx build -f deploy/docker/Dockerfile.frontend \
  --build-context site-ui=./distributions/example/frontend/site-ui \
  --build-arg SITE_UI_API=1 --load -t local/frontend:example .
docker run --rm --entrypoint cat local/frontend:neutral /app/site-ui-manifest.json
docker run --rm --entrypoint cat local/frontend:example /app/site-ui-manifest.json
```

The first manifest must report `kind: "neutral"`, and the second
`id: "example"`. CI runs both builds on every console or example-module change
and checks the example image's assets. It never builds your module, so test
your own image and assets.

## Maintaining the host

For changes to the Site UI support itself. Paths are under
`apps/frontend/src/site-ui/` unless noted.

- `resolve.js` selects the module and writes the generated files; `prepare.js`
  runs it before the npm dev, build, type-check and test scripts. Webpack,
  TypeScript, Vitest and Tailwind read that selection, so tests cover what the
  image compiles. A bare `tsc` on the base project misses the module; use
  `npm run type-check`.
- `containment.js` enforces the import rule in every webpack compilation.
  `verify-imports.js`, the earlier source check, may miss what that guard
  catches but must never reject a module it accepts.
- `module.tsx` checks the client module as it loads, normalizes its optional
  exports and filters `authMessages`. `meta.ts` filters `metaMessages`.
- `moduleRendersRoute()` in `SiteUiBoundary.tsx` decides which routes the
  module renders, from its exports and never from a distribution id. The page
  chrome (`PublicRouteBoundary.tsx`), the document language (`SiteDocument.tsx`)
  and the error page read it. `routes.ts` has the closed list of public routes.
- `apps/frontend/scripts/site-ui/prepare-module.mjs` stages a module from a
  build context and, after `next build`, assembles the standalone bundle and
  its assets.
- `apps/frontend/tests/fixtures/site-ui-demo/` is a small independent module
  that exists to expose coupling. Don't add a distribution-specific branch to
  shared code to make it pass.

These checks hold a module to the interface but aren't a sandbox: a
compiled-in module could reach around the host facade, and nothing proves its
runtime behavior, CSS scope or accessibility. After changing the wiring, check
rendered pages in a browser, because tests of the generated files can't show
that the browser got the styles.
