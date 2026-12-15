import { execFileSync } from "node:child_process";

import { pythonRegex } from "./parity/regex.ts";

export const shaPattern = pythonRegex(String.raw`^(?:[a-f0-9]{40}|[a-f0-9]{64})\Z`);
export const prPattern = pythonRegex(
  String.raw`^https?://([a-z0-9.-]+(?::[0-9]+)?/[a-z0-9_.~/-]+?)/(?:-/)?(?:pull|pulls|merge_requests|pull-requests|pullrequest)/([1-9][0-9]{0,18})/?\Z`,
  "i",
);

type HeadRequest = {
  checkout: string;
  expectedRepo: string | undefined;
  expectedPr: string | undefined;
};
type HeadResult = { check: string; observed?: string };

function observe(command: string, args: string[], cwd: string): string {
  try {
    return execFileSync(command, args, {
      cwd,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
      timeout: 5000,
      maxBuffer: 4096,
    }).trim();
  } catch {
    return "";
  }
}

function matchesRepo(actual: string, expected: string): boolean {
  return (
    expected.includes("/") &&
    (actual === expected || actual.slice(actual.indexOf("/") + 1) === expected)
  );
}

function compare(head: string, observed: string, source: string): HeadResult {
  if (!shaPattern.test(observed)) return { check: "unavailable" };
  return observed === head ? { check: source } : { check: "head-mismatch", observed };
}

function forgeHead(
  head: string,
  status: string,
  repo: string,
  number: string,
  cwd: string,
): HeadResult {
  const raw = observe(
    "gh",
    ["pr", "view", number, "--repo", repo, "--json", "headRefOid,state"],
    cwd,
  );
  try {
    const result = JSON.parse(raw) as { headRefOid?: unknown; state?: unknown } | null;
    if (typeof result?.headRefOid !== "string" || typeof result.state !== "string") {
      return { check: "unavailable" };
    }
    const checked = compare(head, result.headRefOid.toLowerCase(), "forge");
    if (checked.check === "forge" && status === "DONE" && result.state !== "OPEN") {
      return { check: "closed-pr" };
    }
    return checked;
  } catch {
    return { check: "unavailable" };
  }
}

export function verifyHead(
  receipt: { HEAD: string | null; PR: string | null; STATUS: string },
  request: HeadRequest,
): HeadResult {
  const [, declaredRepo = "", declaredNumber = ""] = receipt.PR?.match(prPattern) ?? [];
  const repo = declaredRepo.toLowerCase();
  const expectedRepo = request.expectedRepo?.toLowerCase() ?? "";
  if (
    request.expectedPr !== undefined &&
    (receipt.PR !== null || receipt.STATUS === "DONE") &&
    declaredNumber !== request.expectedPr
  ) {
    return { check: "wrong-pr" };
  }
  if (repo && !matchesRepo(repo, expectedRepo)) return { check: "wrong-repo" };
  if (receipt.HEAD === null) return { check: "no-head" };
  const forge = repo.startsWith("github.com/") && repo.split("/").length === 3;
  if (forge) {
    const targetRepo =
      request.expectedPr !== undefined && expectedRepo.startsWith("github.com/")
        ? expectedRepo
        : repo;
    return forgeHead(
      receipt.HEAD,
      receipt.STATUS,
      targetRepo,
      request.expectedPr ?? declaredNumber,
      request.checkout,
    );
  }
  const observed = observe("git", ["rev-parse", "--verify", "HEAD^{commit}"], request.checkout);
  return compare(receipt.HEAD, observed.toLowerCase(), "checkout");
}
