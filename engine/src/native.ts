import process from "node:process";

import { main } from "./main.ts";

process.exitCode = await main();
