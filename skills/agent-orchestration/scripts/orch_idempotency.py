"""Optional durable result receipts for one CLI mutation at a time per key."""

import hashlib
import json
import os
import re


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
    fingerprint = _fingerprint(args)
    with core._file_lock(path + ".lock"):
        try:
            with open(path, encoding="utf-8") as handle:
                receipt = json.load(handle)
        except FileNotFoundError:
            receipt = None
        except ValueError as exc:
            raise ValueError("inspect the unreadable idempotency receipt before retrying the mutation") from exc
        if receipt is not None:
            return _replay(receipt, fingerprint)
        # Reserve the key before any side effects, so a killed process cannot repeat a partial mutation.
        core._atomic_text(path, json.dumps({"fingerprint": fingerprint}), mode=0o600)
        result = invoke(args)
        core._atomic_text(path, json.dumps({"fingerprint": fingerprint, "result": result}), mode=0o600)
        return result


def _fingerprint(args):
    params = {name: value for name, value in vars(args).items()
              if not name.startswith("_") and name != "idempotency_key"}
    payload = json.dumps([os.getcwd(), params], sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _replay(receipt, fingerprint):
    if not isinstance(receipt, dict) or receipt.get("fingerprint") != fingerprint:
        raise ValueError("reuse the original command and arguments for this key or pass a new --idempotency-key")
    result = receipt.get("result")
    if (not isinstance(result, dict) or type(result.get("status")) is not int
            or not all(isinstance(result.get(channel), str) for channel in ("stdout", "stderr"))):
        raise ValueError("inspect the interrupted mutation and its receipt before retrying with a fresh key")
    return result
