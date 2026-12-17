# One-time npm setup

Run the bootstrap from the repository root. The operator needs access to the
npm package scope and a GitHub CLI session for the release repository. When npm
reports a logged-out session, run the login command it prints.

```sh
python3 tools/npm_bootstrap.py
python3 tools/npm_bootstrap.py --apply
```

The first command plans the changes. Both commands inspect package metadata
and trusted publisher state. Open each URL reported as `need: npm-2fa <url>`
and approve it in the browser. For `need: npm-2fa otp`, enter the authenticator
code in the same terminal. A classic OTP challenge requires interactive stdin.
The bootstrap waits for the npm client to finish the challenge.
If approval times out, the bootstrap shows the npm error codes without
sensitive details and tells you to rerun the same command to resume setup.

The plan reports the effective tag pattern and the operations that can
prompt for 2FA. It checks existing trust entries before writing. Then it
processes each package in manifest order, publishing and deprecating the
placeholder, configuring trust and reading the result back as needed.

| Seven-package operation | npm writes | Trust reads | Maximum prompts |
| --- | ---: | ---: | ---: |
| Fresh `--apply` | 21 | 7 | 28 |
| `--apply --renew-trust`, seven matching unvalidated entries | 14 | 14 | 28 |
| Fresh `--apply --skip-trust` | 14 | 0 | 14 |
| Add trust after `--skip-trust` | 7 | 14 | 21 |

These are single-pass counts, excluding login, separate plans and retries.
A fresh run writes seven publishes, seven deprecations and seven trust
creations. Renewal reads each entry, revokes it by ID, creates its
replacement and reads it back. A validated entry needs only the first read.
The [npm trust guide](https://docs.npmjs.com/cli/commands/npm-trust/)
describes the five-minute skip option for batch configuration. Select it
during [web authentication](https://docs.npmjs.com/about-two-factor-authentication/)
when available. One approval suffices only if the registry applies the
same window to all operations and the batch finishes within it.

**Public registry observation pending** — record the operator's approval
count and link the [#622 run report](https://github.com/swarm-ax/agent-orchestration/issues/622).

## Settings

The bootstrap runs `npx -y npm@latest` by default. Set `AO_NPM_COMMAND` to
an executable and any prefix arguments, with shell-style quoting for paths
that contain spaces.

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

The script creates the GitHub environment with a custom deployment policy
allowing only branch `main` for the reservation and tags matching `v*` for releases.
It checks existing policies before setting up trust. If GitHub
denies a configuration step, the script can still claim and deprecate names.
It defers trust writes and prints the exact `gh api` command for an
administrator. Rerun after the administrator completes that step.

## Reservations and resuming

The first manual publication is `0.0.0` under `latest`. Its only files
are `package.json` and a README directing readers to the release page.
It has no `bin` or lifecycle scripts. The bootstrap immediately
deprecates the version with `reserved; not yet released`, verifies the
message by reading the exact version back, and reports
whether `latest` points to it. A rerun skips the publish for existing
names and skips deprecation once the registry shows the exact message.
The first real release will replace `latest`.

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
   or `ENEEDAUTH`) with the marker still absent on readback prompts renewal,
   even after partial success. Other publish failures prompt a run retry.
   When the guard or publisher prompts renewal, run
   `python3 tools/npm_bootstrap.py --apply --renew-trust` and dispatch again
   promptly. A partial run resumes with the same command from step 2.

PRs changing npm inputs run `python3 -m tools.npm_publish check` to dry-pack
and hash the manifest packages without registry writes or OIDC. A weekly
run checks the same command with `npm@latest`.

Run `python3 -m tools.npm_publish verify` to dry-pack the inert markers
and check each registry record without OIDC, writes or the release lock.
Missing versions print `not reserved yet`. Existing versions must pass
the same integrity, tag and provenance checks as the publisher.

For a loopback rehearsal run
`AO_TEST_REAL_NPM=1 python3 -m unittest -v tests.test_npm_consumer.RealNpmTests`.
It downloads the CLI with `npx -y npm@latest` into a temporary cache,
uses both manifests and simulates GitHub, OIDC and provenance. It skips
if the CLI is unavailable.

In the checked-in manifest, `trusted_publisher.branch` defaults to `main`
and `trusted_publisher.tag_pattern` defaults to `v*` (a literal prefix
followed by one wildcard). Forks overriding them must update the workflow
ref comparisons and ancestry check to match. Run
`python3 -m unittest tests.test_npm_publish` to check alignment.

## Enable real releases

The release tool pushes a tag and creates the GitHub release. Only a
published release on a `v*` tag reachable from `main` can publish a real
version. The `npm-publish` concurrency group serializes runs across runners.
The repository release lock serializes writers sharing a Git common directory.

Set `AO_NPM_PUBLISH` only at repository level. It defaults to unset.
The dry run reads only repository variables. Defining it at organization
level could enable the workflow without appearing in that plan. Every value
except `1` prints `npm: disabled` without entering the environment.
`python3 tools/repo.py release` reports the switch in its dry run.
Until C2 supplies a complete verified batch, enabling publication holds
before any npm writes. Once the engine and packer are ready, enable it with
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

If both `tag_prefix` and `trusted_publisher.tag_pattern` are present, they
must match even when the CLI overrides the prefix. Use a literal tag
prefix ending in one wildcard. The switch names the
environment variable whose value must be `1` for real releases. Match it
to the repository variable in the workflow. Keep the workflow's tag filter
and the bootstrap environment policy aligned.

A single `wrapper.bin` still works. For multicall commands, set
`"bins": {"tools": "bin/tools", "other": "bin/tools"}` inside `wrapper`.
Aliases start with a letter or digit and may also contain dots, underscores
and hyphens. All point to one launcher. If you also set `"bin": "tools"`,
the map must include `"tools": "bin/tools"`.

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
Real release writes remain blocked pending C2.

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
