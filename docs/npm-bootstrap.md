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

A fresh default `--apply` for all seven names performs exactly **21 npm
writes**: seven publishes, seven deprecations, and seven trust creations.
Each can prompt for 2FA. The seven trust readbacks can also prompt if the
registry challenges reads. The separate login, if needed, is outside this
count. npm documents a five-minute 2FA skip option for batching trust
configuration. Publish, deprecate, and trust all use the CLI's same web-auth
retry helper. Whether the service applies one five-minute approval across all
three operations, or how many prompts an account will see, remains unverified
against the public registry. [npm trust](https://docs.npmjs.com/cli/commands/npm-trust/)
· [npm 2FA](https://docs.npmjs.com/about-two-factor-authentication/)
· [npm CLI authentication helper](https://github.com/npm/cli/blob/v12.2.3/lib/utils/auth.js)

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
allowing only tags matching `v*`, following this repository's release tag
convention. It checks existing policies before setting up trust. If GitHub
denies a configuration step, the script can still claim and deprecate names.
It defers trust writes and prints the exact `gh api` command for an
administrator. Rerun after the administrator completes that step.

## Reservations and resuming

The first manual publication is `0.0.0` under `latest`. Its only files
are `package.json` and a README directing readers to the release page.
It has no `bin` or lifecycle scripts. The bootstrap immediately
deprecates the version with `reserved; not yet released` and reports
whether `latest` points to it. A rerun skips the publish for existing
names and skips deprecation once the registry shows the exact message.
The first real release will replace `latest`.

Before writing, the bootstrap checks the registry for `0.0.1-reserved.0`
under the `reserved` tag with provenance metadata. If this marker is
absent and the placeholder is more than 36 hours old, the plan reports
`action: renew trust (--renew-trust)` with the affected packages and
exits non-zero. The same check runs in dry runs.

An unvalidated trusted publisher entry expires after two days and stays
listed. The npm CLI provides no expiry field. Use `--apply --renew-trust`
no more than two days before the first OIDC publish. This explicitly
acknowledges the renewal action and replaces matching publisher entries
by ID, then verifies their replacements. If any publisher differs from
the target, the bootstrap holds the batch before writing. For seven
already claimed and deprecated packages with seven matching entries,
renewal performs **14 npm writes** (seven revocations and seven creations).
Each can prompt for 2FA, as can the trust reads. The OIDC marker publish
belongs to the release workflow.

Use `--apply --skip-trust` to claim and deprecate names and configure the
GitHub environment while omitting all trust operations. From fresh state,
it performs **14 npm writes** (seven publishes and seven deprecations),
each of which can prompt. The 36-hour guard still applies. A later
explicit renewal can create the missing trust entries.

After the first successful trusted publish, enable **Require two-factor
authentication and disallow tokens** in each package's **Publishing
access** settings. [Trusted publisher expiry](https://docs.npmjs.com/trusted-publishers/#trusted-publisher-configuration-expiry)
