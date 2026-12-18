"""Validate the consumer fields of an npm packages manifest before any file or npm call."""

import re

BIN_NAME = r"[a-zA-Z0-9][a-zA-Z0-9._-]*"
LICENSE_EXPRESSION = re.compile(r"[A-Za-z0-9.+ ()-]+", re.ASCII)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
EXPORT_RESERVED = ("", "..", ".", "node_modules")


def launcher_path(wrapper):
    """The file every platform package ships; the wrapper's launcher is its source."""
    if wrapper.get("aliasLaunchers"):
        return "bin/" + wrapper["bin"]
    bins = wrapper.get("bins")
    return next(iter(bins.values())) if bins else "bin/" + wrapper["bin"]


def relative_path(value, field):
    """A normalised relative POSIX path: no absolute root, backslash, control or dot segments."""
    if (type(value) is not str or not value or CONTROL.search(value) or "\\" in value
            or value.startswith("/") or any(part in ("", ".", "..") for part in value.split("/"))):
        raise ValueError(field)
    return value


def validate_wrapper(wrapper):
    primary = wrapper.get("bin")
    if "bin" in wrapper and not re.fullmatch(BIN_NAME, primary):
        raise ValueError("wrapper bin")
    alias_launchers = wrapper.get("aliasLaunchers", False)
    if type(alias_launchers) is not bool:
        raise ValueError("wrapper aliasLaunchers")
    if "bins" in wrapper:
        bins = wrapper["bins"]
        if (not isinstance(bins, dict) or not bins
                or any(not re.fullmatch(BIN_NAME, alias) or not re.fullmatch("bin/" + BIN_NAME, path)
                       for alias, path in bins.items())
                or (primary and bins.get(primary) != "bin/" + primary)):
            raise ValueError("wrapper bins")
        if alias_launchers:
            if (any(path != "bin/" + alias for alias, path in bins.items()) or primary not in bins
                    or len({alias.lower() for alias in bins}) != len(bins)):
                raise ValueError("wrapper aliasLaunchers bins")
        elif len(set(bins.values())) != 1:
            raise ValueError("wrapper bins")
    elif alias_launchers:
        raise ValueError("wrapper aliasLaunchers bins")
    elif not primary:
        raise ValueError("missing wrapper bin")
    if type(wrapper.get("includeDist", False)) is not bool:
        raise ValueError("wrapper includeDist")
    if "exports" in wrapper:
        validate_exports(wrapper["exports"])
    if "extraFiles" in wrapper:
        validate_extra_files(wrapper["extraFiles"], wrapper.get("includeDist", False))


def validate_exports(exports):
    """Node's rules: targets stay inside the package; keys are all subpaths or all conditions."""
    if type(exports) not in (str, dict):
        raise ValueError("wrapper exports")

    def target(value):
        if (not value.startswith("./") or "\\" in value or CONTROL.search(value)
                or any(part in EXPORT_RESERVED for part in value[2:].split("/"))):
            raise ValueError("wrapper exports target")

    def walk(value, conditions):
        if type(value) is str:
            target(value)
        elif value is None:
            return
        elif type(value) is list and value:
            for item in value:
                walk(item, True)
        elif type(value) is dict and value:
            subpaths = [key.startswith(".") for key in value]
            if (conditions and any(subpaths)) or (any(subpaths) and not all(subpaths)):
                raise ValueError("wrapper exports keys")
            for key, item in value.items():
                if (not key or (all(subpaths) and key != "." and not key.startswith("./"))
                        or key.isdigit() or CONTROL.search(key)):
                    raise ValueError("wrapper exports keys")
                walk(item, True)
        else:
            raise ValueError("wrapper exports")

    walk(exports, False)


def exports_targets(exports):
    """Every non-wildcard string target of a validated `exports`."""
    if type(exports) is str:
        return [] if "*" in exports else [exports]
    if type(exports) is list:
        return [target for item in exports for target in exports_targets(item)]
    if type(exports) is dict:
        return [target for item in exports.values() for target in exports_targets(item)]
    return []


def validate_extra_files(paths, include_dist):
    """Compare case-folded: tarballs are extracted on case-insensitive filesystems too."""
    if type(paths) is not list or not paths:
        raise ValueError("wrapper extraFiles")
    seen = []
    for path in paths:
        relative_path(path, "wrapper extraFiles path")
        folded = path.casefold()
        if folded.split("/")[0] in ("package.json", "bin") or (include_dist and folded.split("/")[0] == "dist"):
            raise ValueError("wrapper extraFiles collision")
        if any(folded == other or folded.startswith(other + "/") or other.startswith(folded + "/")
               for other in seen):
            raise ValueError("wrapper extraFiles duplicate")
        seen.append(folded)


def validate_license(data):
    """Return the manifest's optional `license` and `licenseFile` for the packages."""
    fields = {}
    if "license" in data:
        value = data["license"]
        if (type(value) is not str or len(value) > 100 or not LICENSE_EXPRESSION.fullmatch(value)
                or value != value.strip()):
            raise ValueError("license")
        fields["license"] = value
    if "licenseFile" in data:
        fields["licenseFile"] = relative_path(data["licenseFile"], "licenseFile")
    return fields
