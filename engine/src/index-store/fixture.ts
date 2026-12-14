import { boot } from "./boot.ts";
import { run } from "./session.ts";
const value = process.env.TEST_BOOT;
run(value === undefined ? boot() : value ? { kind: "test", value } : null, (name, io) => {
  if (process.env.TEST_PHASE === name) {
    if (process.env.TEST_ERROR !== undefined)
      throw Object.assign(new Error("injected"), { errcode: Number(process.env.TEST_ERROR) });
    io.send({ op: "pause", name });
    io.expect("resume");
  }
});
