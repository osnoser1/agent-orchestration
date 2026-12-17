# One-time npm setup

Run the bootstrap from the repository root. The operator needs access to the
npm package scope and a GitHub CLI session for the release repository. When npm
reports a logged-out session, run the login command it prints.
Run the printed `need: npm login …` and `next: npm …` commands from
outside the parent workspace of a nested checkout. Running them inside
that workspace can trigger its `devEngines` check and fail with
`EBADDEVENGINES`.

```sh
python3 tools/npm_bootstrap.py
python3 tools/npm_bootstrap.py --apply
```

The first command plans the changes. Both commands inspect package metadata
and trusted publisher state. Open each URL reported as `need: npm-2fa <url>`
and approve it in the browser. For `need: npm-2fa otp`, enter the authenticator
code in the same terminal. A classic OTP challenge requires interactive stdin.
The bootstrap waits for the npm client to finish the challenge.

## Approvals and order of operations

The plan shows the effective tag pattern, observed approval counts and
the operation count for the current plan. npm can ask for web approval
on each publish, deprecation and trust operation, including reads.

| Observed seven-package run | Web approvals | Expired links | Source |
| --- | ---: | ---: | --- |
| Fresh apply in a second consumer | About 12 | 2 | [#1083, second-consumer run](https://github.com/swarm-ax/agent-orchestration/issues/1083) |
| This repository before batching, stopped after two full configurations and a third publish | 5 | About 5 | [#1065, 2026-12-17 public session](https://github.com/swarm-ax/agent-orchestration/pull/1065) |
| This repository, batched resume with one package left to deprecate and configure | 2 | — | [#622, 2026-12-17 resume report](https://github.com/swarm-ax/agent-orchestration/issues/622#issuecomment-7804461877) |

The [five-minute skip option](https://docs.npmjs.com/cli/commands/npm-trust/)
worked inconsistently. One approval covered trust creation, the trust
readback and the next publish. Another approval for a read did not cover
a deprecation 30 seconds later. After five minutes without approval npm
returned `E404` on `-/v1/done`, then `EOTP`. The bootstrap reports
`2FA approval expired; rerun the same command to resume` with the error
codes and omits sensitive details. Rerun the original command to continue.

Both planning and applying inspect existing trust before any writes.

1. **Phase A** publishes all missing placeholders in manifest order.
2. **Wait** until the registry returns `0.0.0` for each new package.
   Visibility took about four minutes in the public session.
3. **Phase B** deprecates every pending placeholder, then creates the
   missing trust entries. Renewal revokes each matching unvalidated
   entry by ID before creating its replacement. No verification reads
   interrupt these writes.
4. **Phase C** reads back dist-tags, waits for deprecations to become
   visible, then verifies the changed trust entries last.

Without reuse, allow one prompt per write and one per trust read.
These single-pass counts exclude login, separate plans and retries.

| Seven-package operation | npm writes | Trust reads | Maximum prompts |
| --- | ---: | ---: | ---: |
| Fresh `--apply` | 21 | 7 | 28 |
| Resume the pre-batching state (4 publishes, 5 deprecations, 5 trust creations) | 14 | 8 | 22 |
| `--apply --renew-trust`, seven matching unvalidated entries | 14 | 14 | 28 |
| Fresh `--apply --skip-trust` | 14 | 0 | 14 |
| Add trust after `--skip-trust` | 7 | 14 | 21 |

A fresh run writes seven publishes, seven deprecations and seven trust
creations. A validated entry needs only the initial trust read.

## Settings

The bootstrap runs `npx -y npm@latest` by default. Set `AO_NPM_COMMAND` to
an executable and any prefix arguments, with shell-style quoting for paths
that contain spaces.

Both tools run npm in a private temporary directory. npm still reads the
user's `~/.npmrc` or the user config selected with `NPM_CONFIG_USERCONFIG`.
The checkout and its parent workspace's project-level `.npmrc` files are
outside that context. Put registry credentials in the user config and set
the target registry in the manifest.

The shared manifest is `engine/npm/packages.json`. It defines the
`@swarm-ax/agent-orchestration` wrapper with bin `orch`, six platform package
names and their selectors, and the GitHub trusted publisher target
`swarm-ax/agent-orchestration`, `npm-publish.yml`, and `npm-release`.

Pass `--manifest PATH` or set `AO_NPM_PACKAGES_MANIFEST` to use a fork's
manifest. The `registry` setting defaults to `https://registry.npmjs.org/`.
Commands explicitly select that registry. Package commands also pass the
registry flag for each manifest scope. npm's trust subcommands accept only
the unscoped registry flag, so they use that flag and the scoped environment
configuration. The plan shows the registry it uses.
`reservation_max_age_hours` is a positive integer and defaults to 36.

`propagation_timeout_seconds` is a positive integer and defaults to 600.
Phase A checks the exact `0.0.0` version and phase C checks its deprecation
message. Each wait polls the manifest registry every 12 seconds and shares
one deadline across its pending packages. At the deadline, each still-missing
package that was previously checked can get one final read with a subprocess
timeout of up to 12 seconds per package. If the bootstrap holds, rerun the
same command. After a failed phase A publish, give the registry about four
minutes to show any writes before rerunning.

New trust entries request `--allow-publish --no-allow-stage-publish`.
The public registry also returned staging permission for a publish request.
The bootstrap accepts exactly publish alone or publish and stage publish
together, in either order. Staging alone or any other permission stops
the batch. On interactive reads the bootstrap uses npm's formatted field
boundaries to distinguish keys from multiline values.

The script creates the GitHub environment with a custom deployment policy
allowing only branch `main` for the reservation and tags matching `v*` for releases.
It checks existing policies before setting up trust. Extra tag policies
belong to other packages that share the environment: the script keeps them,
adds only its own missing policies and prints
`environment: <name> also allows tags <patterns> (kept)`. Any other
branch policy widens which branches can deploy, so the script holds
until an administrator removes it. If GitHub
denies a configuration step, the script can still claim and deprecate names.
It defers trust writes and prints the exact `gh api` command for an
administrator. Rerun after the administrator completes that step.

Before its first write, `--apply` checks that an active tag ruleset
restricts creation of every tag the manifest's tag pattern allows.
Without one, anyone with push access could create a tag that may publish.
Repository and organization rulesets count. The ruleset needs the
**Restrict creations** rule and enforcement **Active**, and its target
must include `~ALL`, `refs/tags/<pattern>` or a broader `refs/tags/<prefix>*`.
No exclusion may match a release tag. Patterns other than one trailing `*`
do not count as coverage, and as exclusions they block it. If no ruleset
qualifies, the script holds with the settings URL and the `gh api`
command it used to list tag rulesets. Rerun after an administrator adds
one. The dry run skips this check.

## Reservations and resuming

The first manual publication is `0.0.0` under `latest`. Its only files
are `package.json` and a README directing readers to the release page.
It has no `bin` or lifecycle scripts. After propagation, the bootstrap
deprecates the version with `reserved; not yet released`, verifies the
message by reading the exact version back, and reports
whether `latest` points to it. A rerun skips the publish for existing
names and skips deprecation once the registry shows the exact message.
The first real release will replace `latest`.

`0.0.0-stage` is an inert placeholder from the earlier stage-publish
trust setup. It reserved the name while the staged configuration was
being established. The `darwin-x64` package also lists this harmless
version alongside the regular `0.0.0` reservation. A fresh second-consumer
apply held while its stage placeholder propagated. Rerun the same command.
If the hold says to wait about four minutes first, do so.

Before writing, the bootstrap checks the registry for `0.0.1-reserved.0`
under the `reserved` tag or a real release with SLSA provenance. Either
validates the package and prevents revocation even with `--renew-trust`.
If neither exists and the placeholder is more than 36 hours old, the plan reports
`action: renew trust (--renew-trust)` with the affected packages and
exits non-zero. The same check runs in dry runs.

An unvalidated trusted publisher entry expires after two days and stays
listed. The npm CLI provides no expiry field. Use `--apply --renew-trust`
no more than two days before the first OIDC publish. This explicitly
acknowledges the renewal action and replaces matching publisher entries
by ID, then verifies their replacements. If any publisher differs from
the target, the bootstrap holds the batch before writing. For seven
already claimed and deprecated packages with seven matching unvalidated entries,
renewal performs **14 npm writes** (seven revocations and seven creations).
Each can prompt for 2FA, as can the trust reads. The OIDC marker publish
belongs to the release workflow.

Use `--apply --skip-trust` to claim and deprecate names and configure the
GitHub environment while omitting all trust operations. From fresh state,
it performs **14 npm writes** (seven publishes and seven deprecations),
each of which can prompt. The 36-hour guard still applies. A later
explicit renewal creates the missing trust entries with **seven writes**.
The guard uses the original placeholder timestamp. After renewal it keeps
reporting overdue placeholders until a provenanced marker or release exists.
Publish the marker within two days instead of renewing again.

After the first successful trusted publish, enable **Require two-factor
authentication and disallow tokens** in each package's **Publishing
access** settings. [Trusted publisher expiry](https://docs.npmjs.com/trusted-publishers/#trusted-publisher-configuration-expiry)

## Validate trusted publishing

1. Merge the publish workflow before running the bootstrap with `--apply`.
   Keep real releases disabled. The bootstrap adds the missing rule to an
   existing tags-only environment and refuses unexpected rules.
2. Dispatch from the merged branch within 36 hours of publishing the
   placeholders (bootstrap guard). Unvalidated trust expires after two days.

   ```sh
   gh workflow run npm-publish.yml --ref main -f mode=reserved
   ```

3. Check the run for seven `verified:` lines and record the result on #622.
   The workflow installs `npm@latest` and uses OIDC from `npm-release`.
   It packs inert packages and checks existing versions against the local
   tarball integrity before writing anything. It publishes missing versions
   only, then reads each exact version with `npm view`. Every package must
   have matching integrity, the `reserved` tag on `0.0.1-reserved.0`, and
   SLSA provenance as required by the bootstrap guard. The marker must
   never become `latest`. A failed run prints an `action:` command. Inspect
   mismatches before retrying. Never overwrite a published version.
4. Follow the printed action. An authorization error (`E401`, `E403`, `E404`
   or `ENEEDAUTH`) prompts renewal only when the marker remains absent
   through the propagation deadline. A verified marker after `E403` or
   `E409` lets the run continue. A conflict alone never prompts renewal.
   When the guard or publisher prompts renewal, run
   `python3 tools/npm_bootstrap.py --apply --renew-trust` (or the printed
   `bootstrap_command`) and dispatch again promptly. A partial run resumes with the same command from step 2.

PRs changing npm inputs run `python3 -m tools.npm_publish check` to dry-pack
and hash the manifest packages without registry writes or OIDC. A weekly
run checks the same command with `npm@latest`.

Run `python3 -m tools.npm_publish verify` to dry-pack the inert markers
and check each registry record without OIDC, writes or the release lock.
Missing versions print `not reserved yet`. Existing versions must pass
the same integrity, tag and provenance checks as the publisher.

For a loopback rehearsal run
`AO_TEST_REAL_NPM=1 python3 -m unittest -v tests.test_npm_consumer.RealNpmTests`.
It uses npm on PATH with both manifests and simulates GitHub, OIDC and
provenance. The pack workflow runs both loopback suites with npm latest and npm 11.

In the checked-in manifest, `trusted_publisher.branch` defaults to `main`
and `trusted_publisher.tag_pattern` defaults to `v*` (a literal prefix
followed by one wildcard). Forks overriding them must update the workflow
ref comparisons and ancestry check to match. Run
`python3 -m unittest tests.test_npm_publish` to check alignment.

## Enable real releases

The release tool pushes a tag and creates the GitHub release. Only a
published release on a `v*` tag reachable from `main` can publish a real
version. The `npm-publish` concurrency group serializes runs across runners.
Reservation and release runs also take a local file lock. By default the
lock is `orchestration-release.lock` in the current checkout's Git common
directory. Outside Git, it is
`$XDG_STATE_HOME/agent-orchestration/orchestration-release.lock`, with
`~/.local/state` as the default state directory. Set `AO_NPM_RELEASE_LOCK`
to a shared file path to override either default. Relative paths resolve
from the directory where you invoke the tool. When a writer holds the lock,
another writer reports `release lock busy` and can retry after it is released.
The kernel releases the lock when a writer crashes, even if the lock file
remains on disk.

Set `AO_NPM_PUBLISH` only at repository level. It defaults to unset.
The dry run reads only repository variables. Defining it at organization
level could enable the workflow without appearing in that plan. Every value
except `1` prints `npm: disabled` without entering the environment.
`python3 tools/repo.py release` reports the switch in its dry run.
Keep publication disabled until the workflow stages the payload and release
assets described below. Once ready, enable it with
`gh variable set AO_NPM_PUBLISH --body 1`. To disable it again, run
`gh variable delete AO_NPM_PUBLISH`.

## Use the pipeline from another repository

Keep a thin workflow in the consuming repository. npm trust identifies that
repository, workflow file and environment. Decide whether a reusable workflow
in another repository works only after an owner runs a real reserved OIDC
publish through it.

Start with [the second manifest](../tests/fixtures/npm_consumer/packages.json).
Replace its example scope, publisher and loopback registry. Pass the same
options to the bootstrap and publisher. CLI values take precedence.

| Option | Manifest key | Default |
| --- | --- | --- |
| `--manifest-path` or `--manifest` | chosen on the command line | `engine/npm/packages.json` in the shared checkout |
| `--tag-prefix` | `tag_prefix` | `trusted_publisher.tag_pattern`, then `v*` |
| `--entrypoint` | `entrypoint` | `dist/cli.js` |
| `--enable-switch` | `enable_switch` | `AO_NPM_PUBLISH` |
| none | `bootstrap_command` | `python3 tools/npm_bootstrap.py` |

If both `tag_prefix` and `trusted_publisher.tag_pattern` are present, they
must match even when the CLI overrides the prefix. Use a literal tag
prefix ending in one wildcard. The switch names the
environment variable whose value must be `1` for real releases. Match it
to the repository variable in the workflow. Keep the workflow's tag filter
and the bootstrap environment policy aligned.

Set `bootstrap_command` when the consumer wraps these tools behind its own
entry point, for example `["bun", "run", "npm-bootstrap", "--"]`. It is a
JSON list of non-empty strings without control characters. Bootstrap
`hold: … | next:` lines and the reserved publisher's `--renew-trust`
action print it in place of `python3 tools/npm_bootstrap.py`, followed by
the original options. Holds raised before the manifest loads keep the default.

A single `wrapper.bin` still works. For multicall commands, set
`"bins": {"tools": "bin/tools", "other": "bin/tools"}` inside `wrapper`.
Aliases start with a letter or digit and may also contain dots, underscores
and hyphens. All point to one launcher. If you also set `"bin": "tools"`,
the map must include `"tools": "bin/tools"`.

Every field below is optional. A manifest without them packs the same
tarballs as before. A field with a bad value fails before any npm call.

| Where | Key | Meaning |
| --- | --- | --- |
| `wrapper` | `aliasLaunchers` | `true` packs one launcher file per alias. Default `false`. |
| `wrapper` | `exports` | A string or object copied to the wrapper's `package.json`. |
| `wrapper` | `extraFiles` | Files and directories copied into the wrapper. |
| top level | `license` | SPDX expression written to every package's `package.json`. |
| top level | `licenseFile` | File copied as `LICENSE` into every package. |

**Per-alias launchers.** pnpm shims hide `argv[0]` but run the target file,
so one shared launcher cannot tell which alias ran. With
`"aliasLaunchers": true`, set `bin` to the primary alias and map every alias
to its own path: `"bins": {"tools": "bin/tools", "other": "bin/other"}`.
Supply one launcher at `bin/<primary>` in the consumer and in each
platform directory. Packing copies the wrapper's launcher, bytes and mode,
to `bin/<alias>` for every alias, so the launcher can read its own file name
(`path.basename(__filename)`). Platform packages keep only `bin/<primary>`.
Alias names must differ ignoring case. The release asset check compares
that same `bin/<primary>` file.

**`exports`.** Every string target starts with `./`, stays inside the
package and has no `..`, `.` or `node_modules` segment or backslash. Keys are
all subpaths (`.` or `./x`) or all conditions (no leading dot), as Node
requires. A target without `*` must exist in the staged wrapper
(`./package.json` always does).

**`extraFiles`.** A list of relative POSIX paths under the manifest's
directory, files or directories, copied to the same path in the wrapper
only. Paths reject absolute roots, `..`, `.` and empty segments, backslashes,
duplicates and nesting inside another entry, `package.json`, `bin/` and (with
`includeDist`) `dist/`. Symlinks and special files are rejected anywhere in
the copied tree and in the path leading to it. The tarball check still
compares the pack record with every staged file.

**`license` and `licenseFile`.** `license` allows letters, digits and
`. + ( ) -` with spaces, up to 100 characters. `licenseFile` follows the
`extraFiles` path rules and must be a regular file. It becomes `LICENSE`
in every platform package and in the wrapper, unless `extraFiles` already
lists `LICENSE`. Reservation packages ignore all of these fields.

For a worked example see
[the three-alias fixture](../tests/fixtures/npm_aliases/packages.json).

Stage the build beside the manifest before calling `check` or
`release --dry-run`. For this example supply the executable `bin/tools`
POSIX shell launcher and one executable per target under
`platforms/<unscoped-package-name>/bin/tools`. With `wrapper.includeDist`
set to `true` (default `false`), supply the ESM tree under `dist/`. The
entrypoint becomes the wrapper's `main`. The consumer's launcher selects
the optional native dependency and runs that entrypoint with Node or Bun
when needed. Only the wrapper gets the fallback. Both reservation versions
remain inert even with these settings.

For a local rehearsal from the shared checkout, run

```sh
manifest=tests/fixtures/npm_consumer/packages.json
python3 -m tools.npm_publish check --manifest "$manifest"
GITHUB_REF=refs/tags/tools-v0.1.0 python3 -m tools.npm_publish release --dry-run --manifest "$manifest"
```

The dry run accepts a three-part numeric version after the prefix and runs
`npm publish --dry-run` on each tarball without requiring the release switch.

For a real release, stage the exact GitHub Release executables separately
in `assets/` beside the manifest or pass `--release-assets DIRECTORY`.
Name each file after its unscoped platform package. Preserve the intended
Unix permissions when staging (for example, `0755`). The publisher compares
each tarball executable with that file byte for byte and checks its mode.
The workflow is responsible for sourcing the assets for the tagged release.

Run `python3 -m tools.npm_publish release --manifest "$manifest"` with the
configured switch set to `1` in the trusted repository's release or tag push
job. Before writing, the publisher checks each package’s `latest` and stops
if any tag points to a higher version. It checks each exact version, skips verified
versions and verifies each new platform before publishing the wrapper.
Readback checks integrity, the `latest` tag and provenance. A conflict also
requires verified readback. Both release and reservation jobs poll for
missing versions for up to `propagation_timeout_seconds` (default 600) per
wait, plus the final readback of up to 12 seconds per still-missing package
already checked. Rerun a cancelled job for the same tag with identical inputs to resume.

Use `AO_TEST_REAL_NPM=1 python3 -m unittest tests.test_npm_release` to exercise
release and reservation writes against loopback with the npm CLI on PATH.

This example for `tools-release.yml` assumes staged files in the consumer
checkout. Replace `SHARED_COMMIT_SHA` with the full reviewed commit containing
the shared scripts. The example only rehearses a release and needs no OIDC
permission. Keep the reservation job's dispatch, ancestry and environment
checks from the [publisher](../.github/workflows/npm-publish.yml) when adding
a real reserved publish.

```yaml
on:
  push:
    tags: ['tools-v*']
permissions:
  contents: read
jobs:
  rehearse:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          repository: swarm-ax/agent-orchestration
          ref: SHARED_COMMIT_SHA
          path: shared
          persist-credentials: false
      - run: npm install --global npm@latest --ignore-scripts
      - working-directory: shared
        env:
          TOOLS_PUBLISH: ${{ vars.TOOLS_PUBLISH }}
        run: python3 -m tools.npm_publish release --dry-run --manifest ../packages/tools/npm/packages.json
```
