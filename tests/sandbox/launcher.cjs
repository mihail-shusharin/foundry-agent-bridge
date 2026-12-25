"use strict";
// Test harness only. Runs the Foundry server code from the Electron build
// without opening the Electron window, against a throw-away data folder.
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
console.log(`[harness] electron=${process.versions.electron} node=${process.versions.node} argv=${process.argv.slice(1).join(" ")}`);
const load = relative => import(pathToFileURL(path.join(foundryRoot, relative)).href);

// Same bootstrap order as Foundry's own main.mjs: the commons modules define the globals the server relies on.
load("common/primitives/module.mjs")
  .then(() => load("common/module.mjs"))
  .then(() => load("dist/init.mjs"))
  .then(init => init.default({ args: process.argv, root: foundryRoot, messages: [], debug: false }))
  .then(config => console.log("[harness] server is up on port", config.options.port))
  .catch(error => {
    console.error("[harness] failed to start", error);
    process.exit(1);
  });
