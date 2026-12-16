"""Pack inert reservations, resume trusted publication and verify registry metadata."""

import argparse
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
from tempfile import TemporaryDirectory

from .npm_bootstrap import (DEFAULT_MANIFEST, Hold, NpmCommand, OIDC_MARKER,
                            has_provenance, load_npm_manifest, view, view_records)
from .repo_markdown import load_orch


def release_plan_line(run, root, repo):
    if not repo:
        return "npm: AO_NPM_PUBLISH unknown"
    rc, value = run(["gh", "variable", "get", "AO_NPM_PUBLISH", "--repo", repo], root)
    if rc:
        if "404" in value or "variable AO_NPM_PUBLISH was not found" in value:
            return "npm: disabled (AO_NPM_PUBLISH unset)"
        return "npm: AO_NPM_PUBLISH unknown"
    return "npm: enabled (AO_NPM_PUBLISH=1)" if value.rstrip("\n") == "1" else "npm: disabled (AO_NPM_PUBLISH != 1)"


def pack(npm, packages, target, folder, dry):
    batch = {}
    for index, package in enumerate(packages):
        name = package["name"]
        source = folder / str(index)
        source.mkdir()
        metadata = {"name": name, "version": OIDC_MARKER,
                    "repository": f"git+https://github.com/{target['repository']}.git"}
        (source / "package.json").write_text(json.dumps(metadata))
        (source / "README.md").write_text("Reserved package name. No executable included.\n")
        command = npm.command("pack", str(source), "--pack-destination", str(folder),
                              "--json", "--ignore-scripts", *(["--dry-run"] if dry else []))
        result = npm.read(command)
        if result.returncode:
            raise ValueError(f"pack failed for {name}")
        records = json.loads(result.stdout)
        if isinstance(records, dict) and list(records) == [name]:
            records = [records[name]]
        if not isinstance(records, list) or len(records) != 1:
            raise ValueError(f"unexpected pack output for {name}")
        record = records[0]
        if (not isinstance(record, dict) or record.get("name", name) != name
                or not all(isinstance(record.get(k), str) and record[k].strip() for k in ("integrity", "filename"))
                or Path(record["filename"]).name != record["filename"]):
            raise ValueError(f"invalid pack record for {name}")
        batch[name] = folder / record["filename"], record["integrity"]
    return batch


def verified(npm, name, integrity):
    spec = f"{name}@{OIDC_MARKER}"
    data = view(npm, spec)
    if data is None:
        return False
    inspect = ["npm", "view", spec, "--json", "--registry", npm.registry]
    records = view_records(data)
    if len(records) != 1 or not isinstance(records[0], dict) or records[0].get("version") != OIDC_MARKER:
        raise Hold(f"unexpected metadata for {spec}", inspect)
    data = records[0]
    dist = data.get("dist", {})
    if not isinstance(dist, dict) or dist.get("integrity") != integrity:
        raise Hold(f"integrity mismatch for {spec}", inspect)
    tags = data.get("dist-tags", {})
    marker = {"version": data.get("version"), "dist.attestations": dist.get("attestations")}
    if (not isinstance(tags, dict) or tags.get("reserved") != OIDC_MARKER
            or tags.get("latest") == OIDC_MARKER
            or not has_provenance(marker)):
        raise Hold(f"check reserved tag and provenance for {spec}", inspect)
    return True


def reserve(npm, batch, retry):
    missing = [name for name, (_, digest) in batch.items() if not verified(npm, name, digest)]
    for index, name in enumerate(missing):
        command = npm.command("publish", str(batch[name][0]), "--provenance", "--access", "public",
                              "--ignore-scripts", "--tag", "reserved", "--no-dry-run")
        if npm.read(command).returncode:
            if index == 0 and len(missing) == len(batch) and not verified(npm, name, batch[name][1]):
                raise Hold(f"publish failed for {name}", ["python3", "tools/npm_bootstrap.py", "--apply", "--renew-trust"])
            raise Hold(f"publish failed for {name}", retry)
    for name, (_, digest) in batch.items():
        if not verified(npm, name, digest):
            raise Hold(f"missing reservation for {name}", retry)
        print(f"verified: {name}@{OIDC_MARKER} reserved provenance {digest}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["reserved", "release", "check"])
    mode = parser.parse_args(argv).mode
    if mode == "release" and os.environ.get("AO_NPM_PUBLISH") != "1":
        print("npm: disabled")
        return 0

    retry = (["gh", "run", "rerun", os.environ["GITHUB_RUN_ID"]] if os.getenv("GITHUB_RUN_ID")
             else ["python3", "-m", "tools.npm_publish", "check"])
    try:
        packages, target, registry, _ = load_npm_manifest(DEFAULT_MANIFEST)
        branch = target["branch"]
        if mode == "release":
            if not os.getenv("GITHUB_REF", "").startswith("refs/tags/" + target["tag_pattern"][:-1]):
                raise Hold("unexpected release tag", ["gh", "release", "list"])
            raise Hold("C2 release packer unavailable", ["gh", "issue", "view", "622"])
        if mode == "reserved" and (os.getenv("GITHUB_REF") != "refs/heads/" + branch
                                   or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
                                   or os.getenv("GITHUB_REPOSITORY") != target["repository"]):
            raise Hold(f"dispatch reserved from {branch}", ["gh", "workflow", "run", target["file"],
                                                       "--ref", branch, "-f", "mode=reserved"])
        npm = NpmCommand(["npm"], registry, packages)
        with TemporaryDirectory() as folder:
            batch = pack(npm, packages, target, Path(folder), mode == "check")
            if mode == "check":
                for name, (_, digest) in batch.items():
                    print(f"packed: {name} {digest}")
                return 0
            common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                             text=True).strip()
            with load_orch()._file_lock(Path(common, "orchestration-release.lock"), blocking=False) as acquired:
                if not acquired:
                    raise Hold("release lock busy", retry)
                reserve(npm, batch, retry)
        return 0
    except Hold as error:
        print(f"action: {shlex.join(error.command)} | {error.reason}")
    except (ValueError, OSError, KeyError, AttributeError, TypeError, subprocess.CalledProcessError) as error:
        print(f"action: {shlex.join(retry)} | npm preparation failed ({type(error).__name__})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
