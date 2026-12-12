# GoCortex Spellbook - Local Docker Workflow

GoCortex Spellbook is a toolset for building, validating, and packaging Cortex Platform content packs. It solves the problem of creating compliant content packs without needing to understand the intricacies of the demisto-sdk and Cortex Platform schema requirements.

This guide walks you through building Cortex Platform content packs using Docker on your local machine.

---

## Prerequisites

- Docker installed and running

---

## Get Spellbook

Pull the pre-built image from GitHub Container Registry (preferred):

```bash
docker pull ghcr.io/gocortexio/spellbook:latest
```

`:latest` does not say which build you got. `spellbook --version` reports the
commit an image was built from, so it can confirm what you are actually
running: an image published by CI prints `1.27.0 (<commit>)`, while one built
locally with `docker build` prints `1.27.0 (local build, unstamped)`. Images
published before 1.24.0 predate the build stamp and report a bare version with
no identifier, so match the image ID to tell those apart. The stamp cannot
distinguish two local builds from each other: every local build is unstamped.

All commands in this guide use the registry image. If you prefer to build locally:

```bash
git clone <spellbook-repo-url>
cd gocortex-spellbook
docker build -t ghcr.io/gocortexio/spellbook .
```

The build upgrades the image's Alpine packages to the current security fixes.
Docker caches that step, so when you rebuild later add `--pull --no-cache` to
take the newest base image and fixes rather than the ones from your last build.

---

## Create a Content Instance

Run this command from the directory where you want your content instance created:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook init my-content --author "Your Organisation"
```

This creates a my-content folder containing:

- Packs directory with a SamplePack to get you started
- spellbook.yaml configuration file
- GitHub Actions workflows (optional)

To skip GitHub Actions (Docker-only workflow):

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook init my-content --author "Your Organisation" --no-ci
```

---

## Initialise Git

A Git repository with at least one commit is required for demisto-sdk validation to work.

```bash
cd my-content
git init
git branch -M main
git add .
git commit -s -m "Initial commit"
```

If using a remote repository (optional):

```bash
git remote add origin <your-repo-url>
git push -u origin main
```

---

## Explore SamplePack

Your instance includes a SamplePack with example content. List the available packs:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook list-packs
```

SamplePack holds example parsing, modelling and correlation rules, a dashboard, a report and its first release note; its other folders hold only a .gitkeep.

---

## Create a New Pack

[WARNING] Always use the create command to make new packs. Never copy existing packs directly, as this causes naming conflicts during upload.

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook create MyNewPack --description "My new content pack"
```

This creates a properly structured pack with all required metadata files.

Options:

- `--author "Name"` sets the pack author. Without it, the author from `spellbook.yaml` `defaults.author` is used.
- `--template default|integration|playbook|minimal` selects which content directories are scaffolded.
- `--no-author-image` skips the placeholder author image.

By default `create` scaffolds a placeholder `Author_image.png` (the GoCortexIO
wordmark) at the pack root. Replace it with your own branding, or pass
`--no-author-image` to skip it:

```bash
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook create MyNewPack \
  --author "My Organisation" --no-author-image
```

---

## Validate

Validation checks your pack against demisto-sdk rules. Packs containing Python are also linted with ruff and have their unit tests run, both using the official demisto/content store setup, so lint and test failures surface before store submission rather than in the pipeline. Note this means validate executes your pack's test code:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook validate MyNewPack
```

To validate all packs at once:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook validate-all
```

`validate` also warns about an integration whose README (the `README.md` beside it) does not name every command it declares, which the store rejects (RM110); a tenant installs it either way, so the warning does not fail `validate`. An event collector's `-get-events` command is the one most often missing; give each command its own section, such as `### acme-get-events`. A README saved as UTF-16, as Windows PowerShell 5.1's `>` and `Out-File` write it, is read the way demisto-sdk reads it, so the commands it names are found.

From 1.25.11 `validate` also fails a README beside a prompt-backed (`isllm: true`) or `isInternal` script, a shared `Scripts/README.md` beside flat scripts included (RM103), and an integration that declares two commands with the same name (IN172), which the server refuses to install; neither can be ignored in `.pack-ignore`. It warns when a prompt-backed script is not platform-only (AG101): give the script its own `marketplaces:` list with the single entry `platform`.

### Validate output

`validate` shows demisto-sdk's findings and its verdict. When demisto-sdk passed, the closing summary it writes for a demisto/content pull request - an AG100 note and a "can be force merged" banner - is left out; when it failed, that summary names the failing codes and is shown whole. When it names none, as for a `BA102` (a file demisto-sdk cannot parse), the closing line does: `demisto-sdk failed for MyPack on: BA102`. A pack's `.gitkeep` files are one `[WARN]` finding that lists their folders (`rule: gitkeep_present`). To see the summary, and the temporary Git repository Spellbook sets up when the content directory is not a repository, add `--verbose` (or `-v`) after the pack, or pass `-e SPELLBOOK_VERBOSE=1`. `validate-all`, `build` and `build --all` take the same flag.

When the content directory is not a Git repository, `validate`, `validate-all`, `build` and `upload` create a temporary one for demisto-sdk and remove it however the run ends: passed, failed, refused, or stopped with Ctrl-C or `docker stop` (which a CI job's cancellation also sends). Stopped while validating, `validate`, `validate-all` and `build` say `[INFO] Cancelled` and exit 130. The removal is tried five times, half a second apart, because a Docker Desktop bind mount can refuse it for a moment. A repository that is still there after that is named in a `[WARN]` (`rule: sdk_git_cleanup_failed`); the run's own result stands. Delete that `.git` by hand before the next run: it holds only Spellbook's temporary commit, and until it is gone every run takes the directory for your repository and reuses it.

`build` runs Spellbook's own checks under each pack's banner but, unlike `validate`, does not stop on them: a pack they found errors in is still built and ends on `[WARN] <pack>: built despite 2 findings that fail validate - run: spellbook validate <pack>`, and `upload` ends the same way after `[OK] Upload completed`. A pack whose `pack_metadata.json` cannot be read fails on its own and `build --all` carries on with the rest. With `packaging.create_zip: false` in `spellbook.yaml`, `build` validates and says that no zip was created. Symlinks in a pack are left out of its zip and named in one `[WARN]` (`rule: symlink_left_out`).

### Validating from a git worktree

A git worktree's `.git` is a file naming the main repository's `.git` directory by its path on your machine. Mounted on its own, the worktree leaves that path missing inside the container, so `validate`, `build`, `upload` and `--tag` stop with `sdk_gitdir_unreachable` and name the mount to add. Add the main repository's `.git` at the same absolute path:

```bash
GITDIR="$(git rev-parse --path-format=absolute --git-common-dir)"
docker run --rm \
  -v "$PWD":/content \
  -v "$GITDIR:$GITDIR:ro" \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook validate MyNewPack
```

Drop `:ro` for `bump-version --tag` and `set-version --tag`, which commit and tag in that repository. Mounting the main checkout in place of the worktree is not the same thing: it validates the main checkout's files, not the worktree's.

A worktree added with `git worktree add --relative-paths` names the repository by a relative path instead, so the same-path mount does not help it: mount the directory that holds both the worktree and the repository, and set `-w` to the worktree inside it, for example `-v "$(dirname "$(pwd)"):/work" -w /work/my-worktree` when they sit side by side. A submodule works the same way, with the superproject as that directory.

A `.git` file that git cannot read, or that does not start with `gitdir: ` and a path (an empty or garbled one, say), stops the same commands with the same finding. Committing does not help, because git cannot reach the repository through it: restore the file - `git worktree repair`, run with no path in the main repository, rewrites a worktree's (given the worktree's path, it rewrites the file but reports the broken one as an error) - fix its permissions if it cannot be read, or re-clone.

---

## Pack Attribution

Every pack must carry `CONTRIBUTORS.json` at its root. `validate` fails
without it, so `create` always writes one. A new pack still fails `validate` until its `categories` is set:
`create` says so, and `defaults.categories` in `spellbook.yaml` sets it for
every new pack.

It is seeded with a fixed Spellbook maintainer entry, `["Simon Sigre
(packs@gocortex.io)"]`, NOT with `--author`, which names the publishing
organisation and belongs in `pack_metadata.json`. Replace it with your own
before publishing.

The format is demisto-sdk's: a flat JSON array of names.

```json
[
    "Simon Sigre"
]
```

If you have packs created before this became a requirement, add one line each:

```bash
echo '["Your Name"]' > Packs/MyPack/CONTRIBUTORS.json
```

If `create` reports `[WARN] MyPack: no author configured`, the pack's
`pack_metadata.json` author is empty. Pass `--author "Your Name"`, or set
`defaults.author` in `spellbook.yaml`.

---

## Format Python

When `validate` reports that Python content is not formatted as the pipeline
expects, run:

```bash
docker run --rm \
  -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook format MyNewPack
```

Do NOT run plain `ruff format` instead. It uses ruff's default line length of
88 where the pipeline uses 130, so it splits lines `validate` had already
accepted and the pack ends up further from passing. `spellbook format` uses
the same configuration `validate` checks against.

It changes only the formatting of your pack's Python files, and runs only when
you type it -- lint findings are left for you, since fixing those is a
judgement call.

---

## Build

Building creates a distributable zip file in the artefacts directory:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook build MyNewPack
```

To build all packs:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook build --all
```

If no packs are discovered, `build --all` and `validate-all` exit with a
grepable `[ERROR]` rather than reporting success. This is deliberate: in CI a
missing volume mount would otherwise produce a green pipeline and an empty
release. SamplePack is excluded from discovery; build it directly by name. An
instance holding only SamplePack, as `init` leaves it, gets an `[INFO]` and exit
0 instead, so the CI files `init` writes pass until the first pack is created.

The zip files appear in my-content/artifacts/:

```
my-content/
+-- artifacts/
    +-- MyNewPack-v1.0.0.zip
    +-- SamplePack-v1.0.0.zip
```

---

## Check the Environment

`check-init` reports what spellbook can see: versions, config, and whether the
upload credentials are present.

Pass the same `-e` variables you would pass to `upload`. They are read from
inside the container, so without them `check-init` reports them as not set even
when they are exported on your host - the one command whose job is diagnosis
gives a confidently wrong answer:

```bash
docker run --rm \
  -v "$PWD":/content \
  -e DEMISTO_BASE_URL \
  -e DEMISTO_API_KEY \
  -e XSIAM_AUTH_ID \
  ghcr.io/gocortexio/spellbook check-init
```

The bare `-e NAME` form passes the value through from your shell, so no secret
is written into the command or your shell history.

Missing credentials are reported as `[INFO]`, not a failure - the command still
confirms the instance is ready for local builds. So is a missing Git identity
(`user.name`, `user.email`): only `bump-version --tag` and `set-version --tag`
need one, and they check it themselves before changing anything.

Credentials that are set are checked, and a problem is a `[FAIL]`. The auth ID
must be a number and the API key the long string - a swapped pair is named as
swapped - and neither may carry quotes or a line break (`--env-file` keeps
quotes literally). `DEMISTO_BASE_URL` must start with `https://` (or `http://`)
and carry no quotes, spaces or line break. `DEMISTO_ADVANCED_API_KEY` and
`DEMISTO_API_KEY_ID`, which demisto-sdk sends in preference when set, count as
the key and the auth ID for `check-init` and `upload` alike. With all three
set, as `upload` needs them, `check-init` makes the same first call to the
tenant that `upload` makes, and names the cause if it fails: rejected
credentials, DNS, TLS, a proxy, or a path after the host in
`DEMISTO_BASE_URL`. demisto-sdk reports every one of those as "Could not
connect to the server"; `upload` now runs the same checks before handing over
to it.

Settings the tenant refuses are a `[FAIL]`; no route to the tenant at all (DNS,
proxy, TLS, timeout) is only a `[WARN]`, so `check-init && build --all` still
runs in a CI job that builds without reaching the tenant. Pass `--insecure`
where you would pass it to `upload`.

## Upload

Upload your pack directly to Cortex Platform using the API.

First, set the required environment variables:

```bash
export DEMISTO_BASE_URL="https://your-cortex-instance.xdr.paloaltonetworks.com"
export DEMISTO_API_KEY="your-api-key"
export XSIAM_AUTH_ID="your-auth-id"
```

Then upload:

```bash
# Upload to Cortex Platform
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL \
  -e DEMISTO_API_KEY \
  -e XSIAM_AUTH_ID \
  ghcr.io/gocortexio/spellbook upload Packs/MyNewPack --platform

# Upload with insecure connection (skip certificate validation)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL \
  -e DEMISTO_API_KEY \
  -e XSIAM_AUTH_ID \
  ghcr.io/gocortexio/spellbook upload Packs/MyNewPack --platform --insecure
```

With neither `--platform` nor `--xsiam`, `upload` uploads to Cortex Platform as `--platform` does, and says so in an `[INFO]` line. demisto-sdk's own default is the XSOAR marketplace, which leaves every modelling, parsing and correlation rule out of the upload, so an upload with no flag no longer goes there. `XSIAM_AUTH_ID` is required either way.

### Upload output

`upload` prints one `Uploading <pack> to <url>...` line, then demisto-sdk's own output without the lines that only report progress: its own uploading line, the temporary copy of the pack it zipped, the landing-page notice every repository other than demisto/content gets, the missing-remote notice, and the note that a prompt script is left out of the pack's metadata listing, which reads as if the script were not uploaded, though it is. Upload results, failures, validation findings and questions are always shown. Every line, shown or not, is written to `artifacts/logs/upload-<pack>/console.log`, next to demisto-sdk's own debug log; each upload of the pack replaces them, and a failed upload names the folder. If the folder cannot be created (a read-only `artifacts/`, say), a `[WARN]` says so, every line is shown instead and none is kept, and a failure is still explained. To see every line on the console as well, add `--verbose` (or `-v`) after the pack, or pass `-e SPELLBOOK_VERBOSE=1`:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL \
  -e DEMISTO_API_KEY \
  -e XSIAM_AUTH_ID \
  ghcr.io/gocortexio/spellbook upload Packs/MyNewPack --platform --verbose
```

Validation warnings are counted in one line instead of being printed again, since `validate` and `build` have shown them already:

```text
[WARN] MyNewPack: 1 validation warning (parentheses_in_correlation_name); run: spellbook validate MyNewPack for details
```

In Docker, that command is `docker run --rm -v "$PWD":/content ghcr.io/gocortexio/spellbook validate MyNewPack`. Validation errors are always printed in full, and `--verbose` prints the warnings in full as well.

### Before the upload

`upload` checks two things before it contacts the tenant, with or without `--skip-validation`, because both are about what is uploaded rather than whether the content is valid:

- A pack without `README.md` is refused with an `[ERROR]` (rule `missing_pack_readme`) and exit code 1: demisto-sdk copies the file into the uploaded pack and fails every upload without it. A pack without `.pack-ignore` or `.secrets-ignore` gets one `[WARN]` naming them (rule `missing_pack_files`), and the upload goes ahead. demisto-sdk's PA128 fails `validate` and `build` until all three exist. Empty files are enough; `.pack-ignore` and `.secrets-ignore` are read by demisto-sdk and are not uploaded. A `pack_metadata.json` that is missing, empty, not a JSON object or starts with a UTF-8 byte-order mark is refused the same way (rule `pack_metadata_unreadable`, the finding `validate` gives): demisto-sdk cannot dump such a pack and crashes part-way through the upload.
- Every item the target marketplace will leave out is named (rule `marketplace_drops_item`): an item whose own `marketplaces` list lacks the target, and, in one finding on `pack_metadata.json`, the items that inherit a pack-level list lacking it. demisto-sdk leaves such items out without a message and reports the upload as successful. The usual case is a prompt script marked `[platform]` uploaded with `--xsiam`. A `pack_metadata.json` with no `marketplaces` array, or an empty one, is read as demisto-sdk reads it, as `[xsoar, marketplacev2]`: named under `--platform`, and nothing to report under `--xsiam`. `--strict-marketplace` turns these into errors and refuses the upload before the tenant is contacted.

### When an upload fails

A failed upload ends with `[FAIL] Upload failed`, names the log folder, and exits with demisto-sdk's exit code. Two causes are explained first, because each invites an immediate second upload that does not help:

- `upload_interrupted`: a gateway answered in the tenant's place (`Bad Gateway`, `Service Unavailable` or `Gateway Timeout`), or the connection dropped. The tenant may still be installing the pack, or may never have received it.
- `upload_tenant_busy`: the tenant refused the upload because another install holds its cluster lock (`state must be 'Idle' but it's 'Installing'`). Nothing from this upload was installed.

In both cases, do not re-upload straight away. Check the pack's installed version in the console, wait until no install is in progress, and upload again only if the tenant does not show the version you uploaded. `upload` reads the installed version once and prints it as `[INFO]`; that read cannot show whether an install is still running, and it never turns the failure into a success.

A third cause is named because it reads like a defect in the pack, and may not be one:

- `upload_dry_run_failed`: the tenant refused the upload when its dry run of the install failed, with a bare error code (`Dry Run failed for pack installation, got error (38002)`). Nothing from this upload was installed. The cause is not known: no public reference explains the code, and the same unchanged content has been seen to install on a later attempt, so it can be a passing state of the tenant rather than a defect in the pack. Only that phrase is named; a dry-run refusal that gives some other cause is left as demisto-sdk reported it.

Confirm in the console that the tenant shows no install in progress, then upload once more. If it fails the same way again, treat it as the tenant refusing this content and look at what changed in the pack since its last good install. No installed version is read after this one: the tenant has answered, and a version it lists would be an earlier install's. The exit code stays non-zero.

Three more are named, so the failure says what happened rather than leaving demisto-sdk's bare report:

- `upload_not_permitted`: the upload itself was refused as `Unauthorized`, after the tenant check read the tenant's version with the same key. The key can read but may not be allowed to install content; give it a role that may, such as Instance Administrator.
- `upload_refused_by_page`: the upload was refused with a page rather than the tenant's API answer, usually a firewall's or proxy's HTML. The finding quotes the page's words. demisto-sdk cannot read such an answer and stops with a traceback, which is kept in the log rather than shown.
- `upload_tenant_unreachable`: demisto-sdk could not reach the tenant moments after the tenant check did. Nothing was uploaded; upload again in a minute.

A cluster-lock refusal answered with HTTP 403 is quoted without demisto-sdk's generic "Try checking your API key configuration.", which there points the wrong way.

An upload stopped with Ctrl-C ends `[FAIL] Upload stopped (Ctrl-C)`, and one stopped with `docker stop` (which a CI job's cancellation also sends) ends `[FAIL] Upload stopped (docker stop)`: the pack may already have been sent, so check its installed version in the console before uploading again.

### Existing packs

If you have packs created with an earlier Spellbook version, their `pack_metadata.json` `marketplaces` array may not include `"platform"`. Open each pack's `pack_metadata.json` and ensure the array reads:

```json
"marketplaces": [
  "xsoar",
  "marketplacev2",
  "platform"
]
```

Without `"platform"` in this array, demisto-sdk will skip every content item in the pack during a `--platform` upload.

A prompt-backed script (`isllm: true`) is the exception: it must be platform-only, so give it its own `marketplaces:` list with the single entry `platform` rather than letting it inherit all three. `validate` warns about one that does not.

### Legacy XSIAM upload

The older `--xsiam` flag is still accepted for tenants that have not yet migrated to the unified Cortex Platform. It maps to demisto-sdk's `--marketplace marketplacev2` and silently drops Jobs and any other content type whose parser does not list `MarketplaceV2` as supported. Items whose own `marketplaces` list leaves out `marketplacev2`, such as prompt scripts marked `[platform]`, are named before the upload (see [Before the upload](#before-the-upload)). Prefer `--platform` whenever possible:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  -e DEMISTO_BASE_URL \
  -e DEMISTO_API_KEY \
  -e XSIAM_AUTH_ID \
  ghcr.io/gocortexio/spellbook upload Packs/MyNewPack --xsiam
```

---

## Version Management

Spellbook provides commands for managing pack versions.

Show current version information:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook version MyNewPack
```

Set a specific version:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook set-version MyNewPack 2.0.0

# Set version and create Git tag (stages all pack files)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook set-version MyNewPack 2.0.0 --tag -m "What changed in 2.0.0"
```

Bump version automatically:

```bash
# Bump revision (1.0.0 -> 1.0.1) - default behaviour
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack

# Bump revision explicitly (1.0.0 -> 1.0.1)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --revision

# Bump minor version (1.0.0 -> 1.1.0)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --minor

# Bump major version (1.0.0 -> 2.0.0)
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --major

# Bump version and create a Git tag
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --tag -m "Fix the widget parser"
```

---

## Git Configuration for Tagging

When using the `--tag` flag with `bump-version` or `set-version`, the container needs access to your Git identity to create commits and tags. The `--tag` flag stages all files in the pack directory, commits them, and creates a Git tag. Mount your local git config file:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --tag -m "Fix the widget parser"
```

`--tag` commits the release note as it stands, so give the note with `-m`, which also becomes the commit message and the README history entry, or write `ReleaseNotes/<version>.md` first. Without either, Spellbook refuses rather than tag the placeholder note, and it refuses a tag that already exists, both before writing anything.

Use the `--message` or `-m` flag to specify a custom commit message for CI/CD integration (e.g., auto-closing issues):

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook bump-version MyNewPack --tag -m "Closes #123"
```

The `:ro` suffix mounts the file as read-only for security. Without this mount, `bump-version --tag` and `set-version --tag` stop with "[ERROR] Git identity not configured" and change nothing.

---

## Harmless Warnings

The following warnings can be safely ignored during normal operation:

[INFO] "Could not get repository properties: Remote named 'origin' didn't exist"

demisto-sdk prints this, several times per pack, when your content repository is a local-only Git repository with no remote configured. It is expected behaviour for local-only development and does not affect building or validation, so `validate`, `validate-all`, `build` and `upload` leave it out of what they show; `--verbose` (or `-e SPELLBOOK_VERBOSE=1`) shows it, and `upload` also keeps it in the upload log. A content directory that is not a Git repository at all does not produce it: the temporary repository Spellbook creates there is given a placeholder remote, `https://spellbook.invalid/local/packs.git`, which is never contacted.

[INFO] "AG100 validation in the pre-commit GitHub Action fails..."

This is informational text about GitHub Actions validation, part of the summary demisto-sdk writes for a demisto/content pull request. It does not indicate an error with your local build process. `validate` and `build` show it only when demisto-sdk reported a failure, or with `--verbose`.

One demisto-sdk warning is hidden rather than left for you to ignore: google-api-core's `FutureWarning` that Google's support for the running Python version ends within a year. It is about the Python inside the image, not your content, and it printed on every validate, build and upload. To see it, pass `-e PYTHONWARNINGS=default` to `docker run`.

---

## Summon (Import from Platform)

The summon command imports content exported from the Cortex Platform, and
creates prompt scripts from prompt text.

### Importing Correlation Rules

Export correlation rules from XSIAM as JSON, then pipe to the summon command:

```bash
cat exported_rules.json | docker run -i --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook summon correlation MyPack
```

For interactive paste (paste JSON, then press Ctrl+D - or Ctrl+Z then Enter on Windows):

```bash
docker run -it --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook summon correlation MyPack
```

The command:
- Parses the JSON array of correlation rules, or rules authored as YAML (below)
- Removes platform-specific fields (rule_id, simple_schedule, etc.)
- Adds required fields (global_rule_id, fromversion) when a rule lacks them,
  and warns about a fromversion below 8.4.0, the version spellbook gives
  the items it generates
- Keeps each `xql_query` byte for byte (CRLF and CR become LF), and writes
  long lines unfolded
- Updates the rule's file when the pack already holds the rule (see below), or
  creates a new file in Packs/MyPack/CorrelationRules/

### Placing Authored Correlation Rules (YAML)

A correlation rule authored as YAML goes through the same import: one rule as a
mapping, several as a list, or several documents separated by `---`. Input that
opens with `[` is read as a JSON array; anything else is read as YAML.

```bash
cat MyRule.yml | docker run -i --rm \
  -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon correlation MyPack
```

### How a Summoned Rule Finds Its File

A rule from either form is placed as given - its `xql_query` kept byte for
byte, `//` comments, blank lines and trailing spaces included, apart from CRLF
and CR, which become LF - and its
identity is resolved against the pack, so summoning a revised rule, or
re-importing a tenant export of a rule already in the pack, updates it rather
than installing a second copy on the tenant:

- a rule carrying a `global_rule_id` updates the file that holds that id,
  whatever the file is called
- a rule without one updates the file holding a rule of the same name, and
  keeps that file's `global_rule_id`
- either is reported as `[OK] <rule>: updated <file>`, and the file keeps its
  name; a renamed rule also gets an `[INFO]` line saying so
- a rule without a `fromversion` keeps the one the updated file has, so
  re-importing a tenant export, which carries none, never lowers it
- a rule matching neither is a new file, `[OK] <rule>: created <file>`, named
  `MyPack_<rule name>.yml` (the pack prefix `validate` checks for is added
  unless the name already starts with it, and spaces and hyphens become
  underscores, so the name never mixes separators), and is given a
  `global_rule_id` if
  it carries none; it never takes the name of a file already in the folder

A rule whose name a file in the pack holds under a different `global_rule_id`,
an id two files already share, or a name or id repeated within one input is
refused with an `[ERROR]`: the tenant would install one rule twice, or let two
replace each other. `[INFO]` lines say when an id was kept from the pack or
newly assigned, or `fromversion` kept or added. A multi-line field with a
trailing space or a tab cannot be written as a `|` block, so it is written as
one quoted line with a `[WARN]` naming the line to fix. A JSON array holding
anything other than rule objects is refused whole, with nothing written.

### Importing a Data Model Rule

Copy a data model (XDM) rule from the tenant rule editor, including its
`[MODEL: dataset="..."]` header, then pipe the XIF to the summon command:

```bash
cat rule.xif | docker run -i --rm \
  -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon datamodel MyPack
```

For interactive paste (paste the XIF, then press Ctrl+D - or Ctrl+Z then Enter on Windows):

```bash
docker run -it --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon datamodel MyPack
```

The command writes the three-file modelling rule package (`.yml`, `.xif`,
`_schema.json`) with matching filenames into `Packs/MyPack/ModelingRules/`. The
package is named after the dataset by default (for example
`cloudflare_account_audit_raw` becomes `CloudflareAccountAudit`). Options:

- `--name "Base Name"` overrides the derived name, keeping its casing; the `ModelingRule` suffix is appended automatically. A name that leaves no base - only the suffix, or no ASCII letter or digit - is refused.
- `--fromversion X.Y.Z` sets the version the rule declares (default 8.4.0). A value not of that form is refused. Sibling modelling rules in one pack must not share it; summon warns when one does.
- `--minimal-schema` writes only `_raw_log` to the schema instead of inferring columns from the rule body, with a `[WARN]` naming the columns the rule reads that it leaves out.

To model several datasets, add several `[MODEL: dataset=...]` blocks to one
`.xif` rather than summoning each dataset into its own directory. Two modelling
rule directories in a pack declaring the same `fromversion` cannot both
activate on the tenant: one wins and the rest install and model nothing.
`summon datamodel` prints a `[WARN]` when the pack already holds a rule at the
version it writes, `validate` reports it as an error (`modeling_rules_collide`)
and `upload` refuses it; `--fromversion` sets a distinct version where the
version-variant layout is genuinely wanted.

Schema columns are inferred from the fields the rule reads, each dataset's from
its own `[MODEL:]` block and the `[RULE:]` sections that block calls, so
`_raw_log` is declared only when the rule reads it. Review the inferred types
before uploading: most are written as `string`, and the `[WARN]` output names
the columns whose type most likely needs correcting.

### Import a Parsing Rule

Copy the rule text from the tenant editor, including its `[INGEST: ...]`
header, and pipe it in:

```bash
cat rule.xif | docker run --rm -i \
  -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon parsing MyNewPack
```

For interactive paste (paste the XIF, then press Ctrl+D - or Ctrl+Z then Enter
on Windows):

```bash
docker run -it --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon parsing MyNewPack
```

`-i` is what connects your terminal to the container. Without it Docker gives
the container an empty stdin, so the command reads end-of-file immediately and
exits before you can paste anything.

A terminal passes at most 4095 bytes of one pasted line and drops the rest
without a sign. The importers print a `[WARN]` naming a pasted line that
reached that length; pipe long one-line content, such as minified JSON, in
instead.

This writes the two-file parsing rule package (`.yml` and `.xif`) with
matching stems into `ParsingRules/`, named after the target dataset. Use
`--name` to override the name.

Use the importer rather than creating the pair by hand. demisto-sdk finds the
`.xif` from the `.yml` stem, so a directory holding only a `.xif` registers no
content item at all: the pack validates, uploads and installs, and the rule
never runs.

### Creating a Prompt Script

`summon prompt` writes a prompt-backed (LLM) script - `isllm: true` - from
prompt text. Pipe the prompt in, or keep it in a file inside the content
directory and pass `--prompt-file`. It does not take a paste: with a terminal
on stdin (`-it` and no `--prompt-file`) it stops with an `[ERROR]`, because the
terminal passes at most 4095 bytes of one pasted line and drops the rest.

```bash
cat prompt.txt | docker run -i --rm \
  -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt \
  --pretty-name "Triage Prompt" --comment "Scores an issue." --tier Flash

docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook summon prompt MyPack --name TriagePrompt \
  --prompt-file prompts/triage.txt
```

The file has to be inside the mounted directory: the container cannot see a
path on the host. `--name` becomes the folder, the file name, the id and the
name, and the command writes `Packs/MyPack/Scripts/TriagePrompt/TriagePrompt.yml`
and nothing else - no README, which demisto-sdk's RM103 fails on a prompt
script.

The prompt is copied word for word into a literal block. Line endings become LF
and trailing line breaks are dropped; blank lines, indentation, trailing spaces
and tabs are kept. The file is read back before it is written, and a prompt that
would not read back exactly is refused rather than stored changed - for example
one holding U+2028, which YAML reads as a line break, or a terminal colour code
copied with it. The prompt is read as UTF-8, piped or from the file, and text
that is not UTF-8 is refused as such.

demisto-sdk itself changes two things when it reads and uploads the script: it
puts quotes round a bare `=` after `simple:` at the end of a line, and turns
`Cortex XSOAR`, and a version after it, into `Cortex`. The file keeps the prompt
as given, and a `[WARN]` names the first line the SDK will change and what it
will upload instead.

Options:

- `--tier Flash|Thinking|Pro`, `--max-output-tokens N` and `--web-search` set `promptConfig` (a tier or token cap not given is left out).
- `--input`, `--input-description` and `--input-required`/`--input-optional` shape the one input (default `issue`, required, described as "The whole issue under triage. Map it to the issue."). Re-running over a script whose input is the other kind says so in a `[WARN]`.
- `--output-path` and `--output-description` shape the one output (default `<name>.Result`).
- `--fromversion` overrides the default 8.15.0, the version a prompt script in this shape has been validated and uploaded at. It is higher than the 8.4.0 other generated content declares, and a `[WARN]` says when the prompt's is higher than every other item in the pack: a tenant older than it will not get the prompt, and the rest of the pack is unaffected.

The script is for the `platform` marketplace only. Re-running over a prompt
script overwrites it, with a `[WARN]`. A name that would replace anything else
is refused before anything is written: a code script (a YAML without
`isllm: true`, or a folder holding `.py`, `.js` or `.ps1` files), a name another
script in `Scripts/` already has as its id (a flat `script-<name>.yml`
included), or a script folder whose name differs from `--name` only in case,
which on macOS and Windows is the same folder.

---


## Uplifting an Existing Repo

A pack created before a value was set in `spellbook.yaml` keeps the empty value
it was scaffolded with, and nothing carried a later change down to it.
`sync-defaults` fills them in: `url`, `email` and `githubUser` from
`spellbook.yaml`, and a missing or empty `CONTRIBUTORS.json`, with the default
credit `create` writes. A filled `CONTRIBUTORS.json` is left as it is.

```bash
# report what would change, write nothing
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook sync-defaults --all

# make the changes
docker run --rm -v "$PWD":/content \
  ghcr.io/gocortexio/spellbook sync-defaults --all --apply
```

Only EMPTY fields are filled. A pack holding a different value keeps it and the
difference is reported, so a deliberate per-pack choice is never discarded.
Nothing is written without `--apply`. A pack whose `pack_metadata.json` or
`CONTRIBUTORS.json` is not valid JSON is skipped and left untouched, and the
command exits 1.

`categories` is not synced. It is a per-pack decision, and `validate` already
errors on an empty one rather than guessing a value.

For findings that are not identity values - a missing `isFetchEvents`, a
description without a full stop - `demisto-sdk validate --fix` handles a fair
share. It rewrites the whole YAML rather than patching it, so check the diff on
any file carrying comments.

---

## Command Reference

All commands below assume you are in the my-content directory. The standard Docker invocation is:

```bash
docker run --rm \
  -v "$PWD":/content \
  -v ~/.gitconfig:/home/spellbook/.gitconfig:ro \
  ghcr.io/gocortexio/spellbook <command>
```

Replace `<command>` with any of the following:

| Action | Command |
|--------|---------|
| Initialise instance | init my-content --author "Your Name" (from the folder that will hold it) |
| Check environment | check-init |
| List instances | list-instances (from the folder that holds your instances) |
| List packs | list-packs |
| Create pack | create PackName |
| Create pack without author image | create PackName --no-author-image |
| Validate pack | validate PackName |
| Validate all | validate-all |
| Validate with demisto-sdk's full output | validate PackName --verbose |
| Format pack Python | format PackName |
| Build pack | build PackName |
| Build all | build --all |
| Build without validation | build --all --no-validate |
| Upload pack (to Cortex Platform) | upload PackName (or upload Packs/PackName) |
| Upload to Cortex Platform | upload Packs/PackName --platform |
| Upload to XSIAM (legacy) | upload Packs/PackName --xsiam |
| Upload without validation | upload Packs/PackName --platform --skip-validation |
| Show version | version PackName |
| Set version | set-version PackName X.Y.Z |
| Bump version | bump-version PackName |
| Bump revision | bump-version PackName --revision |
| Bump minor | bump-version PackName --minor |
| Bump major | bump-version PackName --major |
| Bump and tag | bump-version PackName --tag -m "What changed" |
| Bump with message | bump-version PackName --tag -m "Closes #123" |
| Preview identity sync | sync-defaults --all |
| Apply identity sync | sync-defaults --all --apply |
| Rename content | rename-content PackName (temporarily disabled - refuses and prints manual steps) |
| Import correlations | summon correlation PackName (with stdin) |
| Place an authored correlation rule | summon correlation PackName (with a YAML rule on stdin) |
| Import data model rule | summon datamodel PackName (with stdin) |
| Import parsing rule | summon parsing PackName (with stdin) |
| Create prompt script | summon prompt PackName --name ScriptName (with stdin or --prompt-file) |
| Generate from template | summon template intel_retrohunt PackName --set KEY=VALUE (one --set per token; add -i to docker run to be asked for any left out) |
| List templates | summon template --list |
