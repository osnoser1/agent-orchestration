"""Optional durable result receipts for one CLI mutation at a time per key."""

import hashlib
import json
import os
import re
import time


DEFAULT_RETENTION_DAYS = 7
RETENTION_ENV = "AO_IDEMPOTENCY_RETENTION_DAYS"
_SWEEP_SECONDS = 3600


def execute(core, args, invoke):
    key = args.idempotency_key
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", key):
        raise ValueError("pass a 1–128 character --idempotency-key using letters, digits, '.', '_', ':' or '-'")
    assets = core._opt_str(args, "assets") or core.def_assets()
    root = os.path.join(os.path.dirname(os.path.realpath(assets)), ".idempotency")
    if not os.path.isdir(root):
        os.makedirs(root, mode=0o700, exist_ok=True)
    name = hashlib.sha256(key.encode("ascii")).hexdigest()
    path = os.path.join(root, name + ".json")
    now = time.time()
    expiry = now - _retention_days() * 86400
    _sweep(core, root, now, expiry)
    fingerprint = _fingerprint(args)
    group = core._ledger._group
    durable = group or _local_durable(core, assets)
    with core._file_lock(_receipt_lock(root, name)):
        receipt = _read_receipt(path)
        if receipt is not None and not _expired_result(path, receipt, expiry):
            _check_fingerprint(receipt, fingerprint)
            if durable:
                ledger = receipt.get("ledger") or _ledger_path(core, args, assets)
                core._sibling_module("orch_group").sync_replay(core._ledger, ledger, path, receipt)
            if "result" not in receipt:
                raise ValueError("inspect the interrupted mutation and its receipt before retrying with a fresh key")
            return receipt["result"]
        # Reserve the key before any side effects, so a killed process cannot repeat a partial mutation.
        receipt = {"fingerprint": fingerprint, "ledger": _ledger_path(core, args, assets)}
        core._atomic_text(path, json.dumps(receipt), mode=0o600)
        if group:
            return _grouped_mutation(core, args, invoke, path, receipt, group)
        if durable:
            groups = core._sibling_module("orch_group")
            with groups.group_transaction(), groups.tracking(core._ledger) as single:
                result = _grouped_mutation(core, args, invoke, path, receipt, single)
                if single.sync():
                    raise groups.DurableReplayError("restore storage access and retry with the same idempotency key")
                return result
        return _record_mutation(core, args, invoke, path, receipt)


_durable = None


def _local_durable(core, assets):
    global _durable
    if _durable is None:
        _durable = _read_durability(core, assets)
    return _durable


def _read_durability(core, assets):
    if getattr(core._ledger, "_direct_worker", False):
        return False
    try:
        with open(assets, "rb") as handle:
            text = handle.read()
        if not _may_say_on(text):
            return False
        raw = core._assets._parse_assets(text.decode("utf-8"), assets)
        return core._preference(raw, "daemon.durability") == "on"
    except (OSError, core._AssetsReadError, core._AssetsChoiceError, ValueError):
        return False


def _may_say_on(text):
    """Keep off as cheap as main: parse assets only when a durability key's value is not plainly off.

    Prose without a colon after the word never counts.
    """
    for after in text.split(b"durability")[1:]:
        rest = after[1:] if after[:1] in (b'"', b"'") else after
        rest = rest.lstrip(b" \t")
        if not rest.startswith(b":"):
            continue
        value = rest[1:].lstrip(b" \t")
        if not any(value.startswith(word) and value[len(word):len(word) + 1] in _VALUE_ENDS
                   for word in (b"off", b"'off'", b'"off"')):
            return True
    return False


_VALUE_ENDS = (b"", b" ", b"\t", b",", b"}", b"]", b"#", b"\r", b"\n")


def _grouped_mutation(core, args, invoke, path, receipt, group):
    with group.command():
        result = _record_mutation(core, args, invoke, path, receipt)
        group.owners.append((result, group.keys))
        return result


def _record_mutation(core, args, invoke, path, receipt):
    streams, files = set(), {}
    previous = core._ledger._outputs
    core._ledger._outputs = streams, files
    try:
        result = invoke(args)
    finally:
        core._ledger._outputs = previous
    receipt.update(result=result, streams=sorted(streams),
                   files=[{"path": name, "transient": files[name]} for name in sorted(files)])
    core._atomic_text(path, json.dumps(receipt), mode=0o600)
    return result


def _ledger_path(core, args, assets):
    return os.path.realpath(core._opt_str(args, "ledger") or core.def_ledger(assets))


def _retention_days():
    value = os.environ.get(RETENTION_ENV, str(DEFAULT_RETENTION_DAYS))
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value):
        raise ValueError(f"set {RETENTION_ENV} to a positive whole number of days and retry")
    return int(value)


def _receipt_lock(root, name):
    # Permanent lock files are shared by prefix so their count stays bounded.
    return os.path.join(root, "lock-" + name[:3])


def _read_receipt(path):
    try:
        with open(path, encoding="utf-8") as handle:
            receipt = json.load(handle)
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError("inspect the unreadable idempotency receipt before retrying the mutation") from exc
    if (not isinstance(receipt, dict) or not isinstance(receipt.get("fingerprint"), str)
            or ("ledger" in receipt and not (isinstance(receipt["ledger"], str) and os.path.isabs(receipt["ledger"])))
            or ("result" in receipt and not _valid_result(receipt["result"]))):
        raise ValueError("inspect the invalid idempotency receipt before retrying the mutation")
    return receipt


def _valid_result(result):
    return (isinstance(result, dict) and type(result.get("status")) is int
            and all(isinstance(result.get(channel), str) for channel in ("stdout", "stderr")))


def _expired_result(path, receipt, expiry):
    return isinstance(receipt, dict) and "result" in receipt and os.path.getmtime(path) <= expiry


def _sweep(core, root, now, expiry):
    stamp = os.path.join(root, ".sweep")
    if _recent_sweep(stamp, now):
        return
    with core._file_lock(stamp + ".lock"):
        if _recent_sweep(stamp, now):
            return
        core._atomic_text(stamp, "", mode=0o600)
    with os.scandir(root) as entries:
        for entry in entries:
            if re.fullmatch(r"[a-f0-9]{64}\.json", entry.name):
                _prune(core, root, entry, expiry)


def _recent_sweep(stamp, now):
    try:
        return 0 <= now - os.path.getmtime(stamp) < _SWEEP_SECONDS
    except FileNotFoundError:
        return False


def _prune(core, root, entry, expiry):
    try:
        if entry.stat().st_mtime <= expiry:
            with core._file_lock(_receipt_lock(root, entry.name), blocking=False) as acquired:
                if acquired and _expired_result(entry.path, _read_receipt(entry.path), expiry):
                    os.unlink(entry.path)
    except (FileNotFoundError, ValueError):
        pass


def _fingerprint(args):
    params = {name: value for name, value in vars(args).items()
              if not name.startswith("_") and name != "idempotency_key"}
    payload = json.dumps([os.getcwd(), params], sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _check_fingerprint(receipt, fingerprint):
    if receipt["fingerprint"] != fingerprint:
        raise ValueError("reuse the original command and arguments for this key or pass a new --idempotency-key")
