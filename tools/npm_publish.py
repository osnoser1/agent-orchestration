"""Pack inert reservations, resume trusted publication and verify registry metadata."""

import argparse
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from .npm_bootstrap import (DEFAULT_MANIFEST, DEFAULT_SWITCH, Hold, NpmCommand, OIDC_MARKER,
                            error_code, has_provenance, load_npm_manifest, manifest_arguments, npm_failure,
                            view, view_records)
from .repo_markdown import load_orch


def release_plan_line(run, root, repo, switch=DEFAULT_SWITCH):
    if not repo:
        return f"npm: {switch} unknown"
    rc, value = run(["gh", "variable", "get", switch, "--repo", repo], root)
    if rc:
        if "404" in value or f"variable {switch} was not found" in value:
            return f"npm: disabled ({switch} unset)"
        return f"npm: {switch} unknown"
    return f"npm: enabled ({switch}=1)" if value.rstrip("\n") == "1" else f"npm: disabled ({switch} != 1)"


def stage_payload(root, source, package, packages, target, metadata):
    wrapper = packages[0]
    bins = wrapper.get("bins") or {wrapper["bin"]: "bin/" + wrapper["bin"]}
    launcher = next(iter(bins.values()))
    (source / "bin").mkdir()
    if package is wrapper:
        metadata.update(bin=bins, optionalDependencies={p["name"]: metadata["version"] for p in packages[1:]})
        if wrapper.get("includeDist"):
            metadata.update(type="module", main=target["entrypoint"])
            dist = root / "dist"
            if (dist.is_symlink() or not (root / target["entrypoint"]).is_file()
                    or any(p.is_symlink() for p in dist.rglob("*"))):
                raise ValueError("invalid dist")
            shutil.copytree(dist, source / "dist")
    else:
        root = root / "platforms" / package["name"].split("/")[1]
        metadata.update({k: package[k] for k in ("cpu", "os", "libc") if k in package})
    executable = root / launcher
    if executable.is_symlink() or not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError(f"missing executable {executable}")
    shutil.copy2(executable, source / launcher)


def pack(npm, packages, target, folder, dry, root=None, version=OIDC_MARKER, *, retry):
    batch = {}
    for index, package in enumerate(packages):
        name = package["name"]
        source = folder / str(index)
        source.mkdir()
        metadata = {"name": name, "version": version,
                    "repository": f"git+https://github.com/{target['repository']}.git"}
        if root is None:
            (source / "README.md").write_text("Reserved package name. No executable included.\n")
        else:
            stage_payload(root, source, package, packages, target, metadata)
        (source / "package.json").write_text(json.dumps(metadata))
        command = npm.command("pack", str(source), "--pack-destination", str(folder),
                              "--json", "--ignore-scripts", *(["--dry-run"] if dry else []))
        result = npm.read(command)
        if result.returncode:
            raise npm_failure(result, f"pack failed for {name}", retry)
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
        if root is not None:
            expected = {str(p.relative_to(source)) for p in source.rglob("*") if p.is_file()}
            if {item["path"] for item in record["files"]} != expected:
                raise ValueError(f"unexpected tarball contents for {name}")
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


def reserve(npm, batch, retry, options):
    missing = [name for name, (_, digest) in batch.items() if not verified(npm, name, digest)]
    for name in missing:
        command = npm.command("publish", str(batch[name][0]), "--provenance", "--access", "public",
                              "--ignore-scripts", "--tag", "reserved", "--no-dry-run")
        result = npm.read(command)
        if result.returncode:
            if (error_code(result) in ("E401", "E403", "E404", "ENEEDAUTH")
                    and not verified(npm, name, batch[name][1])):
                retry = ["python3", "tools/npm_bootstrap.py", *options, "--apply", "--renew-trust"]
            raise npm_failure(result, f"publish failed for {name}", retry)
    verify_batch(npm, batch, retry)


def verify_batch(npm, batch, retry=None):
    for name, (_, digest) in batch.items():
        if verified(npm, name, digest):
            print(f"verified: {name}@{OIDC_MARKER} reserved provenance {digest}")
        elif retry is None:
            print(f"not reserved yet: {name}")
        else:
            raise Hold(f"missing reservation for {name}", retry)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["reserved", "release", "check", "verify"])
    manifest_arguments(parser)
    parser.add_argument("--dry-run", action="store_true", help="simulate a tagged release")
    args = parser.parse_args(argv)
    mode = args.mode
    if args.dry_run and mode != "release":
        parser.error("--dry-run requires release")
    options = [] if args.manifest == DEFAULT_MANIFEST else ["--manifest", str(args.manifest)]
    for key in ("tag_prefix", "entrypoint", "enable_switch"):
        if getattr(args, key) is not None:
            options.extend(["--" + key.replace("_", "-"), getattr(args, key)])
    retry = (["gh", "run", "rerun", os.environ["GITHUB_RUN_ID"]] if os.getenv("GITHUB_RUN_ID")
             else ["python3", "-m", "tools.npm_publish", "check", *options])
    try:
        packages, target, registry, _ = load_npm_manifest(args.manifest, args)
        branch = target["branch"]
        version = OIDC_MARKER
        payload = "bins" in packages[0] or packages[0].get("includeDist", False)
        if mode == "release":
            if not args.dry_run and os.environ.get(target["enable_switch"]) != "1":
                print("npm: disabled")
                return 0
            prefix = "refs/tags/" + target["tag_pattern"][:-1]
            ref = os.getenv("GITHUB_REF", "")
            if not ref.startswith(prefix):
                raise Hold("unexpected release tag", ["gh", "release", "list"])
            if not args.dry_run:
                raise Hold("C2 release packer unavailable", ["gh", "issue", "view", "622"])
            version = ref[len(prefix):]
            if not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
                raise Hold("unexpected release version", ["gh", "release", "list"])
            payload = True
        if mode == "reserved" and (os.getenv("GITHUB_REF") != "refs/heads/" + branch
                                   or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
                                   or os.getenv("GITHUB_REPOSITORY") != target["repository"]):
            raise Hold(f"dispatch reserved from {branch}", ["gh", "workflow", "run", target["file"],
                                                       "--ref", branch, "-f", "mode=reserved"])
        npm = NpmCommand(["npm"], registry, packages)
        with TemporaryDirectory() as folder:
            root = args.manifest.parent if payload and mode not in ("reserved", "verify") else None
            batch = pack(npm, packages, target, Path(folder), mode in ("check", "verify"), root, version, retry=retry)
            if mode == "verify":
                verify_batch(npm, batch)
                return 0
            if args.dry_run:
                for name, (tarball, digest) in batch.items():
                    command = npm.command("publish", str(tarball), "--dry-run", "--ignore-scripts",
                                          "--access", "public", "--tag", "latest", "--no-provenance")
                    result = npm.read(command)
                    if result.returncode:
                        retry = ["python3", "-m", "tools.npm_publish", "release", "--dry-run", *options]
                        raise npm_failure(result, f"dry-run failed for {name}", retry)
                    print(f"dry-run: {name}@{version} {digest}")
                return 0
            if mode == "check":
                for name, (_, digest) in batch.items():
                    print(f"packed: {name} {digest}")
                return 0
            common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                             text=True).strip()
            with load_orch()._file_lock(Path(common, "orchestration-release.lock"), blocking=False) as acquired:
                if not acquired:
                    raise Hold("release lock busy", retry)
                reserve(npm, batch, retry, options)
        return 0
    except Hold as error:
        print(f"action: {shlex.join(error.command)} | {error.reason}")
    except (ValueError, OverflowError, OSError, KeyError, AttributeError, TypeError, subprocess.CalledProcessError) as error:
        print(f"action: {shlex.join(retry)} | npm preparation failed ({type(error).__name__})")
    return 1


if __name__ == "__main__":
    sys.exit(main())
