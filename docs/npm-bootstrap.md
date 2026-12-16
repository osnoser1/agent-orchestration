# One-time npm setup

The release operator needs an npm account with write access to the package
scope and a GitHub CLI session with access to the release repository. The
bootstrap runs the latest npm with `npx -y npm@latest`. Set
`AO_NPM_COMMAND` to an executable and any prefix arguments to replace that
command. Quote arguments containing spaces as you would in a shell command.

From the repository root, review the plan and then apply it from a terminal.

```sh
python3 tools/npm_bootstrap.py
python3 tools/npm_bootstrap.py --apply
```

If npm reports a logged-out session, run the printed login command and
rerun the bootstrap. The default is `npx -y npm@latest login --auth-type=web`.
The bootstrap executes the writes sequentially under the
same npm login. Open each URL printed as `need: npm-2fa <url>` and finish the
browser challenge. If npm offers to skip 2FA for five minutes, that choice can
reduce the number of challenges. When the script prints `need: npm-2fa otp`,
type the authenticator code in the same terminal. npm decides when to
challenge each write, so the number of approvals can vary. The script passes
interactive input to npm and emits the challenge URL or a prompt marker.

The script checks the GitHub environment and creates it with the default
settings when absent. If GitHub denies the creation, the script completes
the npm work and reports the exact `gh api` command for an administrator.

## Package and publisher settings

`engine/npm/packages.json` is the package manifest shared by the bootstrap
and future packaging and release tools. It lives beside the engine whose
binaries it describes. The default wrapper is
`@swarm-ax/agent-orchestration` and exposes `orch`. The six platform packages
use the same scope and the suffixes in the manifest. The trusted publisher
defaults to the GitHub repository `swarm-ax/agent-orchestration`, workflow
`npm-publish.yml`, and environment `npm-release`.

To bootstrap a fork, copy the manifest and change `wrapper.name`, each
`platforms[].name`, and the desired `trusted_publisher` fields. Set
`AO_NPM_PACKAGES_MANIFEST` to the copied path or pass `--manifest PATH` to
override it for one run. The manifest also defines the placeholder tag,
`reserved` by default. Reserve version `0.0.0` for the placeholder and use a
higher version for every real release. The bootstrap reads back the tag
after each placeholder publish and holds if the registry applies `latest`
to the placeholder. Publish the first real release under `latest` so
ordinary installs select it.

## Resuming

Rerun the same command after a partial failure. The script skips existing
packages and matching direct-publish trust. Review a mismatch in npm before
changing the trust relationship. The script holds the whole batch before
writing when it sees a mismatch.

npm requires a first successful trusted publish within two days of creating
the entry. When npm lists no entry, rerunning creates it. The CLI's trust
listing can retain an expired entry without exposing its expiry status.
Check the package's trusted publishing settings on npmjs.com if the window
has passed. Use the npm command from the printed checklist to run
`trust list <package> --json` and identify the expired entry. Then run
`trust revoke <package> --id <expired-id>` with the same npm command and rerun the
bootstrap. After the first successful trusted publish, enable **Require
two-factor authentication and disallow tokens** in each package's
**Publishing access** settings.
