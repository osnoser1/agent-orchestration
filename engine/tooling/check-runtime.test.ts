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

        checkRuntimePin(pin, manifest, pin);
        assert.throws(
          () =>
            checkRuntimePin(
              pin,
              { ...manifest, devEngines: { runtime: { ...runtime, version: differentPin } } },
              pin,
            ),
          /devEngines\.runtime/u,
        );
        assert.throws(
          () => checkRuntimePin(pin, { ...manifest, engines: { node: `>=${pin}` } }, pin),
          /engines\.node/u,
        );
        assert.throws(() => checkRuntimePin(pin, manifest, differentPin), /pinned Node/u);
      },
    ),
  );
});
