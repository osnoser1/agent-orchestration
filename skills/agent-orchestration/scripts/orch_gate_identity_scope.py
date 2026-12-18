"""Project-independent discovery and a single comparison for review admission."""
from dataclasses import replace
import os
import shlex
import sys

sys.path.insert(0, os.path.dirname(__file__))
try:
    import orch_gate_contract as c
    import orch_gate_core as gate
    import orch_gate_rule_budget as rule
finally:
    sys.path.pop(0)

counts = rule.counts
SAME = c.Identity(c.SameItem.SAME, c.Reason.VERIFIED)
DISTINCT = c.Identity(c.SameItem.DISTINCT, c.Reason.DIFFERENT)
OUTSIDE = c.Identity(c.SameItem.UNRESOLVED, c.Reason.NO_SHARED_KEY)
UNKNOWN = c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROOF)


def authorizes(identity):
    return identity.relation is c.SameItem.SAME


def same_item(request: c.Request, candidate: c.Candidate) -> c.Identity:
    """The first argument supplies the requested project and its verified aliases."""
    if type(request) is not c.Request or type(candidate) is not c.Candidate:
        raise TypeError("expected request then candidate")
    a, b = request.row, candidate.row
    overlap = not set(a.keys).isdisjoint(b.keys)
    local = bool(a.local_id and b.local_id and a.namespace and b.namespace)
    aliases = set(a.verified_aliases) | {a.project}
    foreign = b.project not in aliases
    paths = a.path_verified and b.path_verified
    path = a.authority and b.authority and a.authority.lower() == b.authority.lower() and a.repo_path == b.repo_path
    # Validate the comparable key before allowing any distinction. The stored spelling
    # matters even when its normalized candidate key collides or its display label was cut.
    short = all(not (r.authority or r.repo_path or r.unqualified) for r in (a, b))
    complete = local or all(
        r.item_id and r.item_id.isascii() and r.item_id.isdigit() and not r.item_id.startswith("0")
        and len(r.item_id) < 32 and not r.unqualified and (short or r.authority and r.repo_path)
        for r in (a, b))
    # An exact local ID or a transport URL has no forge route to compare. With
    # disjoint keys it is outside candidate discovery, not evidence of difference.
    if not overlap and ((a.local_id or a.transport_url) and b.item_id
                        or (b.local_id or b.transport_url) and a.item_id):
        return OUTSIDE
    if complete and not local and a.item_id != b.item_id:
        return DISTINCT
    if not a.project or not b.project:
        return c.Identity(c.SameItem.UNRESOLVED, c.Reason.MISSING_PROJECT)
    if local and a.local_id != b.local_id:
        return UNKNOWN if a.local_id in b.keys or b.local_id in a.keys else DISTINCT
    ambiguous = not a.project_verified if local else not complete or not (paths or short)
    if foreign and overlap and (b.on_lineage or path or ambiguous):
        return c.Identity(c.SameItem.UNRESOLVED, c.LabelConflict(a.project, b.project))
    if not complete:
        return UNKNOWN
    if local:
        return SAME if not foreign and (a.namespace == b.namespace or {a.namespace, b.namespace} <= aliases) else DISTINCT
    if foreign or paths and not path:
        return DISTINCT
    if paths and a.kind_verified and b.kind_verified and a.kind and b.kind:
        return SAME if a.kind == b.kind else DISTINCT
    return UNKNOWN


def project_label(core, raw):
    """Apply the registry basename rule without hiding control characters."""
    if raw is None or (isinstance(raw, str) and not raw.strip(" ")):
        return None
    try:
        key = core._repo_key(c.ProjectLabel(raw)).strip()
        if key in (".", ".."):
            return c.Problem(c.GateFailure.FAILED)
        return None if key == "unknown" else c.ProjectLabel(key)
    except (TypeError, ValueError):
        return c.Problem(c.GateFailure.FAILED)


def _row(change, label, project, fact, key, **kwargs):
    core, refs = change.core, change.core._refs
    claim = refs._claim(core, label)
    keys = {label, core._clean_ref(label)} if label else set()
    info = fact if isinstance(fact, dict) else {}
    item = info.get("item_id", claim and claim[2])
    if not isinstance(item, str):
        item = None
    verified = bool(key and key[0] in ("pr", "issue", "unknown", "github"))
    for value in (claim and claim[2], item, key[2] if verified else None):
        if value:
            keys.add("item:" + (value.lstrip("0") or "0"))
    if key and key[0] in ("legacy", "local"):
        local_id = refs._local_identity(project, label)["local_id"]
        if key[0] == "legacy":
            key = (key[0], key[1], local_id)
        if local_id != key[2] and label != core._clean_ref(key[2]):
            return c.Row(project, tuple(sorted(keys | {key[2]})), **kwargs)
        keys.add(key[2])
        return c.Row(project, tuple(sorted(keys)), key[1], key[2], **kwargs)
    if verified:
        kind, name, item = key
        if kind == "github" or refs.shared_numbers(name):
            kind = "pr"
    else:
        kind = None
        name = info.get("claim") or (claim and claim[0]) or ""
        kwargs["transport_url"] = label.lower().startswith(("ssh://", "git://", "git+ssh://", "ssh+git://"))
        kwargs["unqualified"] = bool(not name and ("://" in label or label.lower().startswith(("https:-", "http:-"))))
        if isinstance(name, str) and name:
            # Reject control and format characters in the raw claim, but take authority and path
            # facts only from a repository #908 qualifies.
            c.IdentityValue(name)
            kwargs["unqualified"] = not (name := refs._qualified(name) or "")
    host, _, path = name.partition("/") if isinstance(name, str) else ("", "", "")
    number = int(item) if isinstance(item, str) and item.isascii() and item.isdigit() and len(item) < 32 else None
    return c.Row(project, tuple(sorted(keys)), authority=host or None, repo_path=path or None,
                 number=number, item_id=item or None, kind=kind, path_verified=verified,
                 kind_verified=kind in ("pr", "issue"), **kwargs)


def _lineage(core, root, row, head):
    base, tip = row.get("base"), row.get("head")
    if not all(isinstance(x, str) and core.COMMIT_SHA.fullmatch(x) for x in (base, tip, head)):
        return None
    if not all(core._review_commit(root, revision) for revision in (base, tip)):
        return None
    for start, end in ((base, tip), (tip, head)):
        rc, _ = core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", start, end)
        if rc:
            return False if rc == 1 else None
    return True


class Scope:
    def __init__(self, change, project, aliases, linked_ref=None):
        self.change = change
        self.directory = getattr(change.args, "_repo_spelling", change.root)
        core = change.core
        self.aliases = aliases
        self.problem = None
        self.project = project = self._project(project)
        self.conflicts = []
        self.possible = []
        self.uncertain = []
        self.anchors = []
        self.restricted = False
        self.limit_run = None
        self.entries = ()
        self.complete = change.args.cmd in ("review-round", "land-check")
        self.identities = {}
        self.verified = set()
        policy_project = None
        if change.explicit:
            try:
                policy = core._project_options(change.root).get("Repo-name")
            except core._policy_module.PolicyReadError:
                policy = None
            if policy and (name := self._project(core._alias_repo(policy, aliases))):
                policy_project = name
                self.verified.add(name)
        names = tuple(sorted(name for k, v in aliases.items() if project and v == project and (name := self._project(k))))
        if core._refs.project_name(core, change.args) in names:
            self.verified.add(project)
        if linked_ref:
            raw = linked_ref
            fact = core._refs.resolve_ref(core, raw, project, change.remotes)
            key = core._refs._decode(core, {"ref_identity": fact})
        else:
            raw, fact = change.raw.strip(), change.identity(project)
            key, _ = change.target(project)
        self.request = self._project_row(raw, project, fact, key, verified_aliases=names,
                                         project_verified=bool(project and policy_project == project))
        self.linked = []
        self.head = None
        self.lineages = {}

    def _project_row(self, label, project, fact, key, **kwargs):
        try:
            return _row(self.change, label, project, fact, key, **kwargs)
        except ValueError:
            # Invalid keys, local IDs and forge coordinates must never become evidence.
            self.problem = c.Problem(c.GateFailure.FAILED)
            return c.Row(None, ())

    def _project(self, raw):
        label = project_label(self.change.core, raw)
        if isinstance(label, c.Problem):
            self.problem = label
            return None
        return label

    def _candidate(self, row):
        change, core = self.change, self.change.core
        label = row.get("ref")
        project = project_label(core, row.get("repo"))
        key = change.historical_key(row)
        namespace = None
        if key and key[0] in ("local", "legacy"):
            namespace = project_label(core, key[1])
            key = (key[0], namespace, key[2]) if isinstance(namespace, str) else None
        problem = next((v for v in (project, namespace) if isinstance(v, c.Problem)), None)
        if problem:
            project = None
        facts = self._project_row(label if isinstance(label, str) else "", project, row.get("ref_identity"), key)
        if problem and not set(self.request.keys).isdisjoint(facts.keys):
            self.problem = problem
        return facts

    def compare(self, row):
        marker = id(row)
        if marker in self.identities and self.identities[marker][0] is row:
            return self.identities[marker][1]
        change, core = self.change, self.change.core
        facts = self._candidate(row)
        project = facts.project
        if (project != self.project and change.explicit and not set(self.request.keys).isdisjoint(facts.keys)
                and row.get("event") in ("review-round", "review-cap")):
            if self.head is None:
                self.head = core._review_commit(change.root, "HEAD") or ""
            pair = (row.get("base"), row.get("head"))
            if all(isinstance(v, str) for v in pair):
                if pair not in self.lineages:
                    self.lineages[pair] = _lineage(core, change.root, row, self.head)
                facts = replace(facts, on_lineage=self.lineages[pair])
        if (change.args.cmd == "land-check" and project and project != self.project and not row.get("base")
                and project not in self.request.verified_aliases and not facts.path_verified and not self.request.path_verified
                and row.get("result") == "findings" and not set(self.request.keys).isdisjoint(facts.keys)
                and self._prior_checkout(row)):
            self.anchors.append(row)
        identity = same_item(c.Request(self.request), c.Candidate(facts))
        self.identities[marker] = row, identity
        return identity

    def _prior_checkout(self, row):
        """Unranged findings may hold after an amend. An anchor cannot authorize coverage."""
        core, root = self.change.core, self.change.root
        anchor = row.get("checkout_head")
        if anchor and core._review_commit(root, anchor):
            return core._git(root, "--no-replace-objects", "merge-base", "--is-ancestor", anchor, "HEAD")[0] == 0
        if not self.verified:
            return False
        if not hasattr(self, "unnamed"):
            rc, roots = core._git(root, "--no-replace-objects", "rev-list", "--max-parents=0", "HEAD")
            self.unnamed = not rc and any(not core._load_repo_policy(root, check_fs=False, base_tip=rev)["parsed"].get("Repo-name")
                                          for rev in roots.split())
        return bool(anchor and self.unnamed)

    def collect(self, entries, legacy):
        self.entries = tuple(entries)
        change = self.change
        if self.complete and not getattr(change.args, "cap", False):
            for _, row in self.entries:
                if (row.get("event") in ("review-round", "implementation", "review-cap")
                        and row.get("ref") and (row.get("head") or row.get("base"))):
                    if change.core._alias_repo(row.get("repo"), self.aliases) == self.project:
                        change.core._refs.shadow_match(row, change.core._ledger_ref_key(row["ref"]) == change.core._ledger_ref_key(change.raw),
                                                       "checkout", self.project)
        self.observations = []
        for pos, row in self.entries:
            event = row.get("event")
            if event not in ("review-round", "review-cap", "select", "select-receipt", "dispatch-check", "implementation"):
                continue
            if event in ("select", "select-receipt", "dispatch-check") and not (
                    row.get("run_id") or row.get("worker_run") or row.get("selection")):
                continue
            match = self.compare(row)
            if isinstance(match.reason, c.LabelConflict):
                self.conflicts.append(match)
                if not row.get("base") and row.get("result") == "findings" and row not in self.anchors:
                    self.anchors.append(row)
            if event not in ("review-round", "review-cap"):
                continue
            admitted = legacy(row)
            scoped = self.change.core._alias_repo(row.get("repo"), self.aliases) == self.project
            admitted = admitted and scoped
            if scoped:
                self.observations.append((row, admitted, match))
                if change.args.cmd != "review-round" or getattr(change.args, "cap", False):
                    self.observe_cap()
            if match in (DISTINCT, OUTSIDE):
                continue
            self.possible.append((pos, row))
            if match.relation is c.SameItem.UNRESOLVED:
                self.uncertain.append(match)
            if counts(match, admitted):
                yield pos, row

    def observe_cap(self):
        change = self.change
        for row, admitted, match in self.observations:
            change.core._refs._observe(change, row, "cap", admitted, match.relation.value,
                                       change.claim[2] if change.claim else None)
        self.observations.clear()

    def excludes_author(self, row, legacy):
        """A turn recorded as the implementer of this exact commit cannot review it."""
        core = self.change.core
        anchor = row.get("checkout_head")
        if anchor and self.change.explicit:
            if self.head is None:
                self.head = core._review_commit(self.change.root, "HEAD") or ""
            if anchor == self.head:
                return legacy
        return False

    def match(self, row, legacy, reader):
        identity = self.compare(row)
        if identity in (DISTINCT, OUTSIDE) and self.linked:
            return any(link.match(row, legacy, reader) for link in self.linked)
        if reader == "linked-issue":
            legacy = legacy and self.change.core._alias_repo(row.get("repo"), self.aliases) == self.project
        if isinstance(identity.reason, c.LabelConflict):
            return False
        if reader in ("cap-update", "selected-review") or (self.restricted and self.change.args.cmd == "land-check"):
            return authorizes(identity)
        return counts(identity, legacy)

    def evaluate(self, rounds, decision, options, cap):
        limit = options["max_rounds"]
        answer = rule.evaluate_budget(c.Spend(cap.ordinary_rounds(rounds, options), limit))
        if not isinstance(answer, c.Budget):
            raise ValueError("repair Review-options.max_rounds and rerun")
        possible = self.change.core._runs.historical(self.possible, evidence=self.change.core._review_rounds._round_evidence)
        unique = {self.change.core._runs.key(r.get("run_id")) or pos: r for pos, r in possible if r["event"] == "review-round"}
        self.restricted = bool(decision or answer.capped or any(r["event"] == "review-cap" or r.get("cap_decision")
                                                               for _, r in possible)
                               or cap.ordinary_rounds(unique.values(), options) >= limit)
        controls = self.conflicts or (self.uncertain if self.restricted else ())
        # This reader only evaluates budget and identity. It cannot grant admission.
        self.blocked = answer.denial is None and gate.identity_hold(controls) is not None
        return answer

    def conflict(self):
        if self.problem:
            self.change.args._identity_stop = True
            return ("replace the invalid project or reference in the request or ledger with a single-line project basename "
                    "or reference without control or format characters and retry")
        if self.conflicts:
            self.change.args._identity_stop = True
            reason = min((item.reason for item in self.conflicts), key=lambda r: (r.requested, r.recorded))
            return self.alias_question(reason.requested, reason.recorded)

    @staticmethod
    def alias_question(requested, recorded):
        return (f"ask the owner to decide whether to map {shlex.quote(requested)} to {shlex.quote(recorded)} "
                "in preferences.ledger.repo_aliases")

    def correction(self, verb):
        change = self.change
        change.args._identity_stop = True
        core = change.core
        if not self.request.path_verified and self.request.authority:
            root = shlex.quote(self.directory)
            print(f'git -C {root} remote add target "$TARGET_FETCH_URL" && git -C {root} fetch target')
        corrections = core._sibling_module("orch_identity_corrections")
        for _, row in self.possible:
            if corrections.uncertain(core, row):
                print("candidate digest: " + corrections.digest(row))
                break
        if self.request.path_verified:
            print(corrections.retry(change, self.project))
        print("keep the restricted attempt until independent item proof is available")
        command = core._orch_command(change.args, "correct-identity", "--repo-dir", self.directory,
                                     preserve=("ledger",))
        return f"hold {verb}; run {command} --dry-run"

    def missing(self, a, foreign=False):
        if self.verified:
            print("verified projects: " + ", ".join(map(shlex.quote, sorted(self.verified))))
        command = ["land-check", *(["--plan"] if a.plan else []), "--repo", self.directory]
        foreign = foreign and bool(self.project)
        prefix = "" if foreign else "name the canonical project and "
        project = shlex.quote(self.project) if foreign else '"$CANONICAL_PROJECT"'
        args = ["--ref", self.change.core._refs.strip_url_credentials(self.change.raw), "--risk", a.risk]
        if not foreign and a.available:
            args.extend(["--available", a.available])
        flags = [f"--{name} {shlex.quote(value)}" if (value := getattr(a, name, None)) else f'--{name} "$REVIEW_{name.upper()}"'
                 for name in ("base", "head")]
        files = [v for name in ("ledger", "catalog") if (value := getattr(a, name, None)) for v in ("--"+name, value)]
        return (f"hold landing; {prefix}run orch.py {shlex.join(command)} --repo-name {project} "
                f"{shlex.join(args)} {' '.join(flags)} {shlex.join(files)}").rstrip()
