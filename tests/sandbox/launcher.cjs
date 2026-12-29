"use strict";
// Test harness only. Runs the Foundry server code from the Electron build
// without opening the Electron window, against a throw-away data folder.
// Works for v11 and for v12+ builds: point it at the install's resources/app folder.
const fs = require("fs");
const path = require("path");
const Module = require("module");
const { pathToFileURL } = require("url");

const [, , foundryRoot, dataPath, ...flags] = process.argv;
const stub = path.join(__dirname, "electron-stub.cjs");
const resolveFilename = Module._resolveFilename;
Module._resolveFilename = function (request, ...rest) {
  return request === "electron" ? stub : resolveFilename.call(this, request, ...rest);
};
process.argv = [process.argv[0], "main.js", `--dataPath=${dataPath}`, ...flags];
const electronVersion = process.versions.electron;
console.log(`[harness] electron=${electronVersion} node=${process.versions.node} argv=${process.argv.slice(1).join(" ")}`);
// As long as the process reports an Electron version, Foundry opens the desktop window. The sandbox
// wants the plain-Node server path, which is the supported way to run without a window.
try { delete process.versions.electron; }
catch ( err ) { console.error("[harness] could not hide Electron from Foundry:", err.message); }
const load = relative => import(pathToFileURL(path.join(foundryRoot, relative)).href);

// Same bootstrap order as Foundry's own main.mjs: the commons modules define the globals the server relies on.
// v11 keeps them in common/primitives/module.mjs and common/module.mjs; later builds renamed both.
const commons = fs.existsSync(path.join(foundryRoot, "common", "server.mjs"))
  ? load("common/primitives/_module.mjs").then(() => load("common/server.mjs"))
  : load("common/primitives/module.mjs").then(() => load("common/module.mjs"));

commons
  .then(() => load("dist/init.mjs"))
  .then(init => init.default({args: process.argv, root: foundryRoot, messages: [], debug: false, portable: false}))
  .then(config => console.log("[harness] server is up on port", config.options.port))
  .catch(error => {
    console.error("[harness] failed to start", error);
    process.exit(1);
  });
