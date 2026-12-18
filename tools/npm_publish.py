"""Pack releases and inert reservations, resume trusted publication and verify registry metadata."""

import argparse
from http import HTTPStatus
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory

from .npm_bootstrap import (ANSI_ESCAPE, DEFAULT_MANIFEST, DEFAULT_SWITCH, Hold, NpmCommand, OIDC_MARKER,
                            error_code, has_provenance, load_npm_manifest, manifest_arguments, npm_failure,
                            view, view_records, wait_for_registry)
from .npm_manifest import exports_targets, launcher_path
from .repo_markdown import load_orch

SEMVER_CORE = r"(0|[1-9][0-9]*)"
SEMVER_IDENTIFIER = r"(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)"
SEMVER_SUFFIX = rf"(?:-{SEMVER_IDENTIFIER}(?:[.]{SEMVER_IDENTIFIER})*)?(?:[+][0-9A-Za-z-]+(?:[.][0-9A-Za-z-]+)*)?"
SEMVER = rf"{SEMVER_CORE}[.]{SEMVER_CORE}[.]{SEMVER_CORE}{SEMVER_SUFFIX}"
VERSION_CONFLICT = re.compile(
    rf"(?:you )?cannot publish over the previously published version(?:\(s\)|s)?(?::\s+{SEMVER})?\.?",
    re.IGNORECASE | re.ASCII,
)
HTTP_STATUS_LINE = re.compile(r"([0-9]{3}) [A-Za-z][A-Za-z ]{0,40}")


def release_plan_line(run, root, repo, switch=DEFAULT_SWITCH):
    if not repo:
        return f"npm: {switch} unknown"
    rc, value = run(["gh", "variable", "get", switch, "--repo", repo], root)
    if rc:
        if "404" in value or f"variable {switch} was not found" in value:
            return f"npm: disabled ({switch} unset)"
        return f"npm: {switch} unknown"
    return f"npm: enabled ({switch}=1)" if value.rstrip("\n") == "1" else f"npm: disabled ({switch} != 1)"


def wrapper_bins(wrapper):
    return wrapper.get("bins") or {wrapper["bin"]: "bin/" + wrapper["bin"]}


def source_path(root, relative):
    """A regular file or directory under root reached without a symlink."""
    path = root
    for part in relative.split("/"):
        path /= part
        if path.is_symlink():
            raise ValueError(f"symlink in {relative}")
    if not path.is_file() and not path.is_dir():
        raise ValueError(f"missing {relative}")
    if path.is_dir() and any(p.is_symlink() or not (p.is_file() or p.is_dir()) for p in path.rglob("*")):
        raise ValueError(f"invalid tree {relative}")
    return path


def copy_extras(root, source, wrapper, target, package):
    """Copy `extraFiles` and the `licenseFile` as LICENSE into one package tree."""
    extras = wrapper.get("extraFiles", []) if package is wrapper else []
    for relative in extras:
        path, destination = source_path(root, relative), source / relative
        if destination.exists():
            raise ValueError(f"extra file collision {relative}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        (shutil.copytree if path.is_dir() else shutil.copy2)(path, destination)
    names = {extra.casefold(): extra for extra in extras}
    provided = "license" in names and source_path(root, names["license"]).is_file()
    if "licenseFile" in target and not provided:
        if "license" in {name.split("/")[0] for name in names}:
            raise ValueError("extra file collision LICENSE")
        path = source_path(root, target["licenseFile"])
        if not path.is_file() or (source / "LICENSE").exists():
            raise ValueError("invalid licenseFile")
        shutil.copy2(path, source / "LICENSE")


def stage_payload(root, source, package, packages, target, metadata):
    wrapper, consumer = packages[0], root
    bins = wrapper_bins(wrapper)
    launcher = launcher_path(wrapper)
    (source / "bin").mkdir()
    if "license" in target:
        metadata["license"] = target["license"]
    if package is wrapper:
        metadata.update(bin=bins, optionalDependencies={p["name"]: metadata["version"] for p in packages[1:]})
        if "exports" in wrapper:
            metadata["exports"] = wrapper["exports"]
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
    if package is wrapper:
        for path in set(bins.values()) - {launcher}:
            shutil.copy2(source / launcher, source / path)
    copy_extras(consumer, source, wrapper, target, package)
    for export in exports_targets(metadata.get("exports")):
        if export != "./package.json" and not (source / export[2:]).is_file():
            raise ValueError(f"missing export target {export}")


def pack(npm, packages, target, folder, dry, root=None, version=OIDC_MARKER, *, retry):
    batch = {}
    if root is not None and "licenseFile" in target and not source_path(root, target["licenseFile"]).is_file():
        raise ValueError("invalid licenseFile")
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


def check_assets(batch, packages, assets, retry):
    path = "package/" + launcher_path(packages[0])
    for package in packages[1:]:
        name = package["name"]
        asset = assets / name.split("/")[1]
        if asset.is_symlink() or not asset.is_file():
            raise Hold(f"missing release asset {asset}", retry)
        with tarfile.open(batch[name][0]) as archive:
            entries = [entry for entry in archive if entry.name == path]
            if len(entries) != 1 or not entries[0].isfile():
                raise Hold(f"expected one executable {path} for {name}", retry)
            entry = entries[0]
            if entry.mode != (asset.stat().st_mode & 0o7777) or not entry.mode & 0o111:
                raise Hold(f"release asset mode mismatch for {name}", retry)
            with archive.extractfile(entry) as binary, asset.open("rb") as expected:
                for chunk in iter(lambda: binary.read(65536), b""):
                    if chunk != expected.read(len(chunk)):
                        raise Hold(f"release asset bytes mismatch for {name}", retry)
                if expected.read(1):
                    raise Hold(f"release asset bytes mismatch for {name}", retry)


def verified(npm, name, integrity, version=OIDC_MARKER, timeout=None):
    spec = f"{name}@{version}"
    data = view(npm, spec, timeout=timeout)
    if data is None:
        return False
    inspect = ["npm", "view", spec, "--json", "--registry", npm.registry]
    records = view_records(data)
    if len(records) != 1 or not isinstance(records[0], dict) or records[0].get("version") != version:
        raise Hold(f"unexpected metadata for {spec}", inspect)
    data = records[0]
    dist = data.get("dist", {})
    if not isinstance(dist, dict) or dist.get("integrity") != integrity:
        raise Hold(f"integrity mismatch for {spec}", inspect)
    tags = data.get("dist-tags", {})
    if version != OIDC_MARKER:
        if not isinstance(tags, dict) or tags.get("latest") != version or not has_provenance(data, release=True):
            raise Hold(f"check latest tag and provenance for {spec}", inspect)
        return True
    if (not isinstance(tags, dict) or tags.get("reserved") != OIDC_MARKER
            or tags.get("latest") == OIDC_MARKER
            or not has_provenance(data)):
        raise Hold(f"check reserved tag and provenance for {spec}", inspect)
    return True


def check_latest(npm, name, version):
    """A prerelease with the same numeric core sorts below the stable target."""
    inspect = npm.command("dist-tag", "ls", name)
    result = npm.read(inspect)
    if result.returncode:
        if error_code(result) == "E404":
            return
        raise npm_failure(result, f"could not read dist-tags for {name}", inspect)
    values = [line.removeprefix("latest:").strip() for line in result.stdout.splitlines()
              if line.startswith("latest:")]
    if not values:
        return
    if len(values) != 1:
        raise Hold(f"unexpected latest tag for {name}", inspect)
    match = re.fullmatch(SEMVER, values[0])
    if not match:
        raise Hold(f"invalid latest version for {name}", inspect)
    if tuple(map(int, match.groups())) > tuple(map(int, version.split("."))):
        raise Hold(f"{name}@{version} would move latest back from {values[0]}", inspect)


def publish_error_line(result, code):
    try:
        summary = json.loads(result.stdout)["error"]["summary"]
    except (ValueError, KeyError, TypeError):
        summary = None
    if not isinstance(summary, str) or not summary.strip():
        lines = ANSI_ESCAPE.sub("", result.stderr or "").splitlines()
        marker = f"npm error code {code}"
        summary = ""
        for header, line in zip(lines, lines[1:]):
            if header == marker and line.startswith("npm error ") and not line.startswith("npm error Log files"):
                summary = line.removeprefix("npm error ")
                # npm's text logger adds a label that is separate from its summary.
                label = code[1:] if re.fullmatch(r"E[0-9]{3}", code or "") else "need auth"
                summary = summary.removeprefix(label + " ")
                break
    return next(iter(ANSI_ESCAPE.sub("", summary).splitlines()), "").strip()


def publish_http_status(prefix, code):
    line = HTTP_STATUS_LINE.fullmatch(prefix)
    number = line[1] if line else (code or "").removeprefix("E")
    if not re.fullmatch(r"[0-9]{3}", number):
        return ""
    try:
        phrase = HTTPStatus(int(number)).phrase
    except ValueError:
        return ""
    canonical = f"{number} {phrase}"
    # npm sometimes drops the number from the summary. In both forms, use
    # the standard phrase rather than trusting a registry's reason phrase.
    return canonical if prefix in (phrase, canonical) and HTTP_STATUS_LINE.fullmatch(canonical) else ""


def publish_error_reason(code, reason, version_conflict):
    if version_conflict:
        return "version already published"
    words = reason.lower()
    if code == "EOTP" or re.search(
            r"\b(?:two[- ]factor|one[- ]time password|(?:otp|2fa) (?:is )?required|without (?:otp|2fa))\b", words):
        return "two-factor authentication (OTP) required"
    if code == "E403" and re.search(r"\bscope\b", words):
        return "no access to the package scope"
    if code in ("E401", "ENEEDAUTH") or (code == "E403" and re.search(
            r"\b(?:trusted publisher|permission|forbidden|access denied|unauthorized|not authorized)\b", words)):
        return "authorization or trusted publisher rejected"
    return "other npm error"


def publish_diagnostic(name, code, summary):
    prefix, put, rest = summary.partition(" - PUT ")
    reason = rest.partition(" - ")[2] if put else summary
    version_conflict = code == "E403" and bool(VERSION_CONFLICT.fullmatch(reason))
    status = publish_http_status(prefix, code) if put else ""
    category = publish_error_reason(code, reason, version_conflict)
    message = f"PUT {name} - {category}"
    return version_conflict, f"{status} - {message}" if status else message


DEFAULT_BOOTSTRAP = ("python3", "tools/npm_bootstrap.py")


def publish_batch(npm, batch, version, retry, options, timeout, bootstrap=DEFAULT_BOOTSTRAP):
    reserved = version == OIDC_MARKER
    tag = "reserved" if reserved else "latest"
    if not reserved:
        for name in batch:
            check_latest(npm, name, version)
    missing = [name for name, (_, digest) in batch.items() if not verified(npm, name, digest, version)]

    def visible(name, remaining):
        return verified(npm, name, batch[name][1], version, remaining)

    if not reserved and missing and missing[0] == next(iter(batch)):
        missing.append(missing.pop(0))
    for name in missing:
        command = npm.command("publish", str(batch[name][0]), "--provenance", "--access", "public",
                              "--ignore-scripts", "--tag", tag, "--no-dry-run")
        result = npm.read(command)
        if not result.returncode:
            if not reserved:
                wait_for_registry([name], timeout, retry, visible)
            continue
        code = error_code(result)
        version_conflict, message = publish_diagnostic(name, code, publish_error_line(result, code))
        publish_error = " | ".join(part for part in (f"npm error code {code}" if code else "", message) if part)
        if reserved and code in ("E401", "E403", "E404", "ENEEDAUTH"):
            renew = [*bootstrap, *options, "--apply", "--renew-trust"]
            wait_for_registry([name], timeout, retry, visible, absent=renew, publish_error=publish_error)
            continue
        if code != "E409" and not version_conflict:
            raise npm_failure(result, f"publish failed for {name}", retry, message=message)
        wait_for_registry([name], timeout, retry, visible, publish_error=publish_error)
    if reserved:
        wait_for_registry(batch, timeout, retry, visible)
    for name, (_, digest) in batch.items():
        print(f"verified: {name}@{version} {tag} provenance {digest}")


def verify_batch(npm, batch):
    for name, (_, digest) in batch.items():
        if verified(npm, name, digest):
            print(f"verified: {name}@{OIDC_MARKER} reserved provenance {digest}")
        else:
            print(f"not reserved yet: {name}")


def release_version(target, dry_run):
    inspect = ["gh", "release", "list", "--repo", target["repository"]]
    prefix = "refs/tags/" + target["tag_pattern"][:-1]
    ref = os.getenv("GITHUB_REF", "")
    if not ref.startswith(prefix):
        raise Hold("unexpected release tag", inspect)
    version = ref[len(prefix):]
    if not re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", version):
        raise Hold("unexpected release version", inspect)
    if not dry_run:
        if version == "0.0.0" or any(part != "0" and part.startswith("0") for part in version.split(".")):
            raise Hold("unexpected release version", inspect)
        if (os.getenv("GITHUB_REPOSITORY") != target["repository"]
                or os.getenv("GITHUB_EVENT_NAME") not in ("push", "release")):
            raise Hold("unexpected release context", inspect)
    return version


def report_hold(error, mode, retry):
    reason = error.reason
    rerun = mode == "release" and error.transient and error.command != retry
    if rerun:
        reason += f" | rerun: {shlex.join(retry)}"
    if mode in ("release", "reserved") and retry[0] == "python3" and "--dry-run" not in retry:
        if error.command == retry or rerun:
            reason += " (requires release workflow context)"
    print(f"action: {shlex.join(error.command)} | {reason}")


def release_lock_path():
    if path := os.environ.get("AO_NPM_RELEASE_LOCK"):
        return Path(path).expanduser()
    name = "orchestration-release.lock"
    try:
        common = subprocess.check_output(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                         env={**os.environ, "LC_ALL": "C"}, stderr=subprocess.PIPE, text=True).strip()
    except FileNotFoundError:
        pass
    except subprocess.CalledProcessError as error:
        if not error.stderr.startswith("fatal: not a git repository"):
            raise
    else:
        return Path(common, name)
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    return state / "agent-orchestration" / name


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["reserved", "release", "check", "verify"])
    manifest_arguments(parser)
    parser.add_argument("--dry-run", action="store_true", help="simulate a tagged release")
    parser.add_argument("--release-assets", type=Path, help="directory of staged GitHub Release executables")
    args = parser.parse_args(argv)
    mode = args.mode
    if (args.dry_run or args.release_assets) and mode != "release":
        parser.error("--dry-run and --release-assets require release")
    options = [] if args.manifest == DEFAULT_MANIFEST else ["--manifest", str(args.manifest)]
    for key in ("tag_prefix", "entrypoint", "enable_switch"):
        if getattr(args, key) is not None:
            options.extend(["--" + key.replace("_", "-"), getattr(args, key)])
    if args.release_assets:
        options.extend(["--release-assets", str(args.release_assets)])
    if args.dry_run:
        options.append("--dry-run")
    retry = (["gh", "run", "rerun", os.environ["GITHUB_RUN_ID"]] if os.getenv("GITHUB_RUN_ID")
             else ["python3", "-m", "tools.npm_publish", mode, *options])
    try:
        packages, target, registry, _ = load_npm_manifest(args.manifest, args)
        branch = target["branch"]
        version = OIDC_MARKER
        payload = "bins" in packages[0] or packages[0].get("includeDist", False)
        if mode == "release":
            if not args.dry_run and os.environ.get(target["enable_switch"]) != "1":
                print("npm: disabled")
                return 0
            version = release_version(target, args.dry_run)
            payload = True
        if mode == "reserved" and (os.getenv("GITHUB_REF") != "refs/heads/" + branch
                                   or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
                                   or os.getenv("GITHUB_REPOSITORY") != target["repository"]):
            raise Hold(f"dispatch reserved from {branch}", ["gh", "workflow", "run", target["file"],
                                                       "--ref", branch, "-f", "mode=reserved"])
        npm = NpmCommand(["npm"], registry, packages)
        with TemporaryDirectory() as folder:
            root = args.manifest.parent if payload and mode not in ("reserved", "verify") else None
            batch = pack(npm, packages, target, Path(folder).resolve(),
                         mode in ("check", "verify"), root, version, retry=retry)
            if mode == "verify":
                verify_batch(npm, batch)
                return 0
            if args.dry_run:
                for name, (tarball, digest) in batch.items():
                    command = npm.command("publish", str(tarball), "--dry-run", "--ignore-scripts",
                                          "--access", "public", "--tag", "latest", "--no-provenance")
                    result = npm.read(command)
                    if result.returncode:
                        raise npm_failure(result, f"dry-run failed for {name}", retry)
                    print(f"dry-run: {name}@{version} {digest}")
                return 0
            if mode == "check":
                for name, (_, digest) in batch.items():
                    print(f"packed: {name} {digest}")
                return 0
            if mode == "release":
                inspect = ["gh", "release", "view", os.environ["GITHUB_REF"].removeprefix("refs/tags/"),
                           "--repo", target["repository"]]
                check_assets(batch, packages, args.release_assets or root / "assets", inspect)
            lock = release_lock_path()
            lock.parent.mkdir(parents=True, exist_ok=True)
            with load_orch()._file_lock(lock, blocking=False) as acquired:
                if not acquired:
                    raise Hold("release lock busy", retry)
                publish_batch(npm, batch, version, retry, options, target["propagation_timeout_seconds"],
                              target.get("bootstrap_command", DEFAULT_BOOTSTRAP))
        return 0
    except Hold as error:
        report_hold(error, mode, retry)
    except (tarfile.TarError, EOFError, ValueError, OverflowError, OSError, KeyError,
            AttributeError, TypeError, subprocess.CalledProcessError) as error:
        report_hold(Hold(f"npm preparation failed ({type(error).__name__})", retry), mode, retry)
    return 1


if __name__ == "__main__":
    sys.exit(main())
