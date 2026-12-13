import assert from "node:assert/strict";
import test from "node:test";

import fc from "fast-check";

import { checkRuntimePin } from "./check-runtime.ts";

await test("runtime pin rejects drift in the manifest and running Node", () => {
  fc.assert(
    fc.property(
      fc.integer({ min: 1, max: 100 }),
      fc.nat(100),
      fc.nat(100),
      (major, minor, patch) => {
        const pin = `${major}.${minor}.${patch}`;
        const differentPin = `${major}.${minor}.${patch + 1}`;
        const runtime = { name: "node", version: pin, onFail: "download" };
        const manifest = {
          devEngines: { runtime },
          engines: { node: `>=${pin} <${major + 1}` },
        };

        const workspace = `allowBuilds:\n  node@runtime:${pin}: true\n`;
        checkRuntimePin(pin, manifest, pin, workspace);
        assert.throws(
          () =>
            checkRuntimePin(
              pin,
              manifest,
              pin,
              `allowBuilds:\n  node@runtime:${differentPin}: true\n`,
            ),
          /allowBuilds/u,
        );
        assert.throws(() => checkRuntimePin(pin, manifest, pin, "allowBuilds:\n"), /allowBuilds/u);
        assert.throws(
          () => checkRuntimePin(pin, manifest, pin, `allowBuilds:\n  node@runtime:${pin}: false\n`),
          /allowBuilds/u,
        );
        assert.throws(
          () =>
            checkRuntimePin(
              pin,
              { ...manifest, devEngines: { runtime: { ...runtime, version: differentPin } } },
              pin,
              workspace,
            ),
          /devEngines\.runtime/u,
        );
        assert.throws(
          () =>
            checkRuntimePin(pin, { ...manifest, engines: { node: `>=${pin}` } }, pin, workspace),
          /engines\.node/u,
        );
        assert.throws(
          () => checkRuntimePin(pin, manifest, differentPin, workspace),
          /pinned Node/u,
        );
      },
    ),
  );
});
