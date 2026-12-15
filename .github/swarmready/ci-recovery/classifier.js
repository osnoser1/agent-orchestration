const precedence = [
    "infrastructure",
    "environment",
    "intermittent-test",
    "functional-defect",
];
const signatures = [
    {
        id: "registry-connection",
        classification: "infrastructure",
        pattern: /^Error response from daemon: (?:Get|Head)[^\r\n]{0,2048}(?:connection reset by peer|TLS handshake timeout|(?:502|503|504) (?:Bad Gateway|Service Unavailable|Gateway Timeout))\s*$/iu,
    },
    {
        id: "runner-communication",
        classification: "infrastructure",
        pattern: /^The (?:self-hosted|hosted) runner (?:lost communication|lost connection|stopped communicating) with (?:the server|GitHub)\b/iu,
    },
    {
        id: "npm-connection",
        classification: "infrastructure",
        pattern: /^npm (?:error|ERR!) code (?:ECONNRESET|ETIMEDOUT)\s*$/iu,
    },
    {
        id: "disk-full",
        classification: "environment",
        pattern: /^(?:(?:Error: )?ENOSPC: |write [^:]{1,512}: )?no space left on device\b/iu,
    },
    {
        id: "runner-oom",
        classification: "environment",
        pattern: /^The container terminated with reason OOMKilled\s*$/iu,
    },
    {
        id: "confirmed-test-retry",
        classification: "intermittent-test",
        pattern: /^SWARMREADY_INTERMITTENT_TEST (?<testId>\S+)\s*$/u,
    },
];
const timestamp = /^\uFEFF?(?:(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.\d+)?Z )?/u;
const errorPrefix = "##[error]";
const runGroup = "##[group]Run ";
const postCleanup = "Post job cleanup.";
const jobCleanup = "Cleaning up orphan processes";
const nonzeroExit = /^Process completed with exit code -?[1-9]\d*\.?\s*$/u;
const functionalFailure = /^\s*(?:AssertionError\b|not ok \d+\b|FAIL\s+|\d+ tests? failed\b)/u;
const stableTestId = /^[A-Za-z0-9][A-Za-z0-9._:/-]{0,119}$/u;
function logSteps(log, hasTimeline) {
    const steps = [];
    let step;
    let headerOpen = false;
    let ended = false;
    for (const raw of log.split(/\r?\n/u)) {
        const prefix = timestamp.exec(raw);
        const line = raw.slice(prefix?.[0].length ?? 0);
        const startsRun = line.startsWith(runGroup);
        if (startsRun || line === postCleanup || line === jobCleanup) {
            if (headerOpen || ended)
                return null;
            if (line === jobCleanup) {
                ended = true;
                step = undefined;
            }
            else {
                step = {
                    header: line,
                    time: Date.parse(`${prefix?.[1]}Z`),
                    output: [],
                    hasError: false,
                };
                steps.push(step);
                headerOpen = startsRun;
            }
        }
        else if (headerOpen) {
            headerOpen = line !== "##[endgroup]";
        }
        else if (line.trim() !== "" && !line.startsWith("##[group]") && line !== "##[endgroup]") {
            const isError = line.startsWith(errorPrefix);
            const message = isError ? line.slice(errorPrefix.length) : line;
            const isFailure = isError || nonzeroExit.test(message);
            if (step === undefined && isFailure)
                return null;
            if (step !== undefined) {
                step.hasError ||= isFailure;
                step.output.push(message);
            }
        }
    }
    return headerOpen || (hasTimeline && !ended) ? null : steps;
}
function failedLogSteps(log, timeline) {
    const steps = logSteps(log, timeline !== undefined);
    if (steps === null)
        return [];
    if (timeline === undefined) {
        if (steps.some(({ header, hasError }) => header.startsWith(runGroup) && !hasError))
            return [];
        return steps.filter(({ hasError }) => hasError);
    }
    // The jobs API supplies conclusions and execution order, including steps with custom names.
    let previousNumber = 0;
    let index = 0;
    const failing = [];
    for (const [position, step] of timeline.entries()) {
        if (step === null ||
            typeof step.name !== "string" ||
            !Number.isSafeInteger(step.number) ||
            step.number <= previousNumber ||
            step.status !== "completed")
            return [];
        previousNumber = step.number;
        if (step.conclusion === "skipped")
            continue;
        const failed = step.conclusion === "failure" || step.conclusion === "timed_out";
        if (!failed && step.conclusion !== "success")
            return [];
        if ((position === 0 && step.name === "Set up job") ||
            (position === timeline.length - 1 && step.name === "Complete job")) {
            if (failed)
                return [];
            continue;
        }
        const logged = steps[index++];
        const start = Date.parse(step.started_at ?? "");
        const end = Date.parse(step.completed_at ?? "");
        const isPost = step.name.startsWith("Post ");
        if (logged === undefined ||
            !(start <= logged.time && logged.time <= end) ||
            (isPost ? logged.header !== postCleanup : !logged.header.startsWith(runGroup)) ||
            (step.name.startsWith("Run ") && logged.header !== `##[group]${step.name}`))
            return [];
        if (failed)
            failing.push(logged);
    }
    return index === steps.length ? failing : [];
}
function resultFor(classification, complete, ids, tests) {
    const signatureIds = [...ids].sort();
    const testIds = [...tests].sort();
    const reason = complete ? `${signatureIds.length} matching signatures` : "incomplete sample";
    return {
        classification,
        complete,
        signatures: signatureIds,
        testIds,
        summary: `CI failure: ${classification} (${reason}, ${testIds.length} test IDs).`,
    };
}
export function parseSignatures(input) {
    if (!Array.isArray(input))
        throw new Error("Provide a JSON array of CI recovery signatures.");
    const ids = new Set(signatures.map(({ id }) => id));
    return input.map((record) => {
        if (typeof record !== "object" ||
            record === null ||
            !("id" in record && "classification" in record && "pattern" in record)) {
            throw new Error("Provide id, classification and pattern for each CI recovery signature.");
        }
        const { id, classification, pattern } = record;
        const failureClass = precedence.find((candidate) => candidate === classification);
        if (typeof id !== "string" ||
            !/^[a-z0-9]+(?:-[a-z0-9]+)*$/u.test(id) ||
            ids.has(id) ||
            failureClass === undefined ||
            typeof pattern !== "string" ||
            pattern.trim() === "") {
            throw new Error("Use a unique kebab-case signature ID, a supported classification and a nonempty pattern.");
        }
        ids.add(id);
        return { id, classification: failureClass, pattern: new RegExp(pattern, "u") };
    });
}
function classifyStep(lines, table) {
    const matched = new Map();
    const testIds = new Set();
    let sawTransient = false;
    for (const line of lines) {
        const hadTransient = sawTransient;
        if (hadTransient && functionalFailure.test(line)) {
            return { classification: "functional-defect", ids: [], testIds };
        }
        for (const { id, classification, pattern } of table) {
            const match = pattern.exec(line);
            if (match === null)
                continue;
            if (classification === "intermittent-test") {
                const testId = match.groups?.testId;
                if (testId === undefined || !stableTestId.test(testId))
                    continue;
                testIds.add(testId);
            }
            if (classification === "functional-defect" && hadTransient) {
                return { classification, ids: [id], testIds };
            }
            sawTransient ||= classification !== "functional-defect";
            const ids = matched.get(classification) ?? new Set();
            ids.add(id);
            matched.set(classification, ids);
        }
    }
    const classification = precedence.find((candidate) => matched.has(candidate)) ?? "functional-defect";
    return { classification, ids: matched.get(classification) ?? [], testIds };
}
export function classifyFailure(sample, extraSignatures = []) {
    if (!sample.complete ||
        sample.logs.length === 0 ||
        (sample.jobSteps !== undefined && sample.jobSteps.length !== sample.logs.length) ||
        sample.logs.some((log) => log === null || log.trim() === "")) {
        return resultFor("functional-defect", false, [], []);
    }
    const table = [...signatures, ...extraSignatures].map(({ id, classification, pattern }) => ({
        id,
        classification,
        pattern: new RegExp(pattern.source, pattern.flags.replaceAll(/[gy]/gu, "")),
    }));
    const matched = new Map();
    const testIds = new Set();
    let undelimited = false;
    for (const [index, log] of sample.logs.entries()) {
        const timeline = sample.jobSteps?.[index];
        if (sample.jobSteps !== undefined && !Array.isArray(timeline)) {
            return resultFor("functional-defect", false, [], []);
        }
        const steps = failedLogSteps(log ?? "", timeline);
        undelimited ||= steps.length === 0;
        for (const { output } of steps) {
            const step = classifyStep(output, table);
            const ids = matched.get(step.classification) ?? new Set();
            for (const id of step.ids)
                ids.add(id);
            matched.set(step.classification, ids);
            if (step.classification === "intermittent-test") {
                for (const id of step.testIds)
                    testIds.add(id);
            }
        }
    }
    const classification = undelimited || matched.has("functional-defect")
        ? "functional-defect"
        : (precedence.find((candidate) => matched.has(candidate)) ?? "functional-defect");
    return resultFor(classification, true, matched.get(classification) ?? [], classification === "intermittent-test" ? testIds : []);
}
