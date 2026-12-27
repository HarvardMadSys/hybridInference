# Releases and upgrades

Run a gateway from a published release, not from `dev`, where contributions
land. See also [Installation](installation.md) and [Deployment](deployment.md).

## Release identity and support

Releases are [GitHub releases](https://github.com/HarvardMadSys/hybridInference/releases)
tagged with the UTC date, `YYYYMMDD`, plus `.1`, `.2` and so on for further
releases that day: dated snapshots with no semantic-version promise. A
maintainer cuts one by moving `main` up to a commit on `dev`, and the `Release`
workflow publishes it with generated notes.

To identify a build, use a date tag (a fixed snapshot with release notes) or a
full commit SHA, plus any local modifications; `main` and `dev` move. An image
digest (`image@sha256:…`) pins the exact container artifact, which may differ
from the host checkout.

Only releases get images: when `main` moves and CI passes, the gateway and
console images are published as `sha-<full-sha>` plus short-SHA aliases (older
ones as `dev-<full-sha>`). Build an unreleased `dev` commit from source. The
`0.1.0` in `pyproject.toml` and `apps/frontend/package.json` identifies no
build.

The release images are `hybridinference-gateway` and `hybridinference-console`
under `ghcr.io/harvardmadsys/`. Update any tools that still pull
`hybridinference-backend` to use `hybridinference-gateway` for new releases.
For a release that predates the rename, build from its source tag if the
old image is unavailable.

The default Docker container is now `hybridinference-gateway`. Update scripts
that address the container directly when you recreate it. The Compose service
is still `backend`, so `make logs s=backend`, `http://backend:8080` and
`BACKEND_IMAGE` keep working.

### Checking where an image came from

Release runs build both images from source, even when the commit's tag already
exists, use no build cache (a run on `main` could read cache that `dev` runs
wrote), and sign the build provenance. A tag or the
`org.opencontainers.image.revision` label is only what the pusher wrote, so
before you pin a digest, check that this repository's CI built it from `main`:

```bash
gh attestation verify oci://ghcr.io/harvardmadsys/hybridinference-gateway@sha256:<digest> \
  --repo HarvardMadSys/hybridInference \
  --signer-workflow HarvardMadSys/hybridInference/.github/workflows/ci.yml \
  --source-ref refs/heads/main --source-digest <full-sha> \
  --deny-self-hosted-runners
```

Images from before signing began have no signature. Release runs (and their
re-runs) whose commit's `.github/workflows/ci.yml` lacks `no-cache: true` on the
image builds used the cache: their images pass the check, but a layer may come
from a `dev` run, so prefer a release built without it.

### Include the version in a bug report

Report against the latest release when you can; fixes reach only later
releases, with no LTS branch, backports or response-time commitment. For an
older version, give its exact revision and say whether the latest release is
affected. Security issues follow
[the security policy](https://github.com/HarvardMadSys/hybridInference/blob/dev/SECURITY.md).
In the checkout used to build or start the service, run:

```bash
git rev-parse HEAD
git describe --tags --exact-match HEAD
git status --short
```

If the second command fails (HEAD isn't a tag), report the SHA. Mention local
changes without pasting secrets or private configuration. For the Compose
stack, add the running images (adjust the container names) and any pinned
digests:

```bash
docker inspect --format '{{.Name}} image={{.Config.Image}} id={{.Image}}' \
  hybridinference-gateway hybridinference-frontend
```

The console footer shows its build SHA if one was supplied (`build dev` or
`local build` means none); the gateway revision is separate.

## Compatibility and breaking changes

Before upgrading, read the notes and linked PRs of every release between yours
and the target, and check the endpoints, streaming and model settings your
clients use: date tags promise no compatibility, and OpenAI compatibility
doesn't cover every provider extension.

A PR that changes an HTTP contract, authentication, a setting or configuration
document, a default or the schema states the old and new behavior, who must
act, the configuration or migration steps, and whether the previous version can
still use the resulting data. Breaking changes are marked in the PR and the
release notes; generated commit summaries don't cover upgrades.

## Upgrade and rollback

1. Record the current and target revisions, the gateway and console image
   identities, and the active distribution. Keep the previous images so a
   rollback needs no rebuild.
2. Read the target's configuration requirements and merge them into the
   deployment's existing `.env`, overlay and secrets; don't replace those with
   example files. An upgrade never rotates secrets. If you rotate one:
   changing `JWT_SECRET_KEY` signs everyone out, changing `API_KEY_SECRET`
   breaks every API key, and changing `ERASURE_FENCE_SECRET` (or
   `API_KEY_SECRET` while it stands in for it) stops the gateway from starting.
   Keep the `.env` you upgraded from until rollback is no longer an option
   ([Upgrading a deployment that kept its settings in `.env`](deployment.md#upgrading-a-deployment-that-kept-its-settings-in-env)).
3. Back up each database and check the backup restores
   ([Backup](database.md#backup)). The backup holds the stored secrets in
   plaintext; protect it like them.
4. Rehearse on a separate deployment with its own storage: migrate with the new
   image ([How the schema is created](database.md#how-the-schema-is-created)),
   start it, and check the startup logs, `/health/ready`, sign-in, an existing
   API key, a routed request and streaming. Repeat the checks with the previous
   image on the migrated database, which is what a failed deploy falls back to.
5. Deploy: migrate with the new image while the old one serves, and restart
   only once that succeeds. On a stack built from source, `make build`
   rebuilds, migrates and recreates the services; `make restart` does none of
   that ([What a change actually requires](deployment.md#what-a-change-actually-requires)).

   `make deploy` instead deploys published images by digest and restores the
   previous ones if acceptance fails
   ([Diagnostics, deployment and recovery](deployment.md#diagnostics-deployment-and-recovery)).
   Check the running image identities and repeat the rehearsal checks before
   sending normal traffic.

   Coming from a release that read site identity, branding and alert rules from
   files, store them in the database too; until then the new release serves
   neutral site settings and built-in alert thresholds
   ([Model and routing documents in the database](configuration.md#model-and-routing-documents-in-the-database)).

### Rolling back

Migrations keep the previous release working on the new schema, so a rollback
restores the previous images and configuration without running their
migrations. `make rollback` returns to the images the last accepted
`make deploy` replaced. Roll back only to a release with database-backed
configuration: Compose no longer passes the variables older releases read
their files through.

A release whose migration drops something older code uses says so in its
notes, and older backends then refuse to start on that database. Going back
past it means [restoring the pre-upgrade backup](database.md#backup) before the
older release starts, and losing later writes. There's no schema downgrade, and
deleting a volume is a reset, not a rollback.
