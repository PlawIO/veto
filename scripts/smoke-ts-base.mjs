#!/usr/bin/env node
// Installs veto-sdk with none of its optional peers, and checks that what it ships still works.
import { execFileSync } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, readdirSync, mkdirSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const root = resolve(new URL("..", import.meta.url).pathname);
const sdkDir = join(root, "packages", "sdk");
const receiptDir = join(root, "packages", "receipt-protocol");
const expectedRuntimeDeps = ["ajv", "picocolors", "veto-receipt-protocol", "yaml"];

function run(cmd, args, options = {}) {
  execFileSync(cmd, args, {
    cwd: options.cwd ?? root,
    stdio: "inherit",
    env: {
      ...process.env,
      npm_config_audit: "false",
      npm_config_fund: "false",
    },
  });
}

run("pnpm", ["--filter", "veto-receipt-protocol", "build"]);
run("pnpm", ["--filter", "veto-sdk", "build"]);

const tmp = mkdtempSync(join(tmpdir(), "veto-ts-base-"));
const packDir = join(tmp, "pack");
const appDir = join(tmp, "app");
mkdirSync(packDir);
mkdirSync(appDir);

// pnpm replaces the workspace: version of veto-receipt-protocol, as it does when publishing.
for (const packageDir of [receiptDir, sdkDir]) {
  run("pnpm", ["--dir", packageDir, "pack", "--pack-destination", packDir]);
}

const tarballs = readdirSync(packDir).filter((entry) => entry.endsWith(".tgz"));
if (tarballs.length !== 2) {
  throw new Error(`expected packed veto-sdk and veto-receipt-protocol tarballs, found ${tarballs.join(", ")}`);
}

run("npm", ["init", "-y"], { cwd: appDir });
run(
  "npm",
  [
    "install",
    "--ignore-scripts",
    "--omit=peer",
    "--omit=optional",
    "--no-audit",
    "--no-fund",
    ...tarballs.map((tarball) => join(packDir, tarball)),
  ],
  { cwd: appDir }
);

const installedPackageJson = JSON.parse(
  readFileSync(join(appDir, "node_modules", "veto-sdk", "package.json"), "utf8")
);
const deps = Object.keys(installedPackageJson.dependencies ?? {}).sort();
if (deps.join() !== expectedRuntimeDeps.join()) {
  throw new Error(`veto-sdk should depend on ${expectedRuntimeDeps.join(", ")}, but depends on ${deps.join(", ")}`);
}

const vetoBin = join(appDir, "node_modules", ".bin", "veto");
const mcpProxyBin = join(appDir, "node_modules", ".bin", "veto-mcp-proxy");
const helpOutput = execFileSync(vetoBin, ["--help"], { cwd: appDir, encoding: "utf8" });
if (!helpOutput.includes("Usage:")) {
  throw new Error("base veto --help did not print usage");
}

const versionOutput = execFileSync(vetoBin, ["version"], { cwd: appDir, encoding: "utf8" });
if (!/^veto v/.test(versionOutput.trim())) {
  throw new Error(`base veto version returned unexpected output: ${versionOutput}`);
}

const mcpProxyHelpOutput = execFileSync(mcpProxyBin, ["--help"], { cwd: appDir, encoding: "utf8" });
if (!mcpProxyHelpOutput.includes("Usage: veto-mcp-proxy")) {
  throw new Error("base veto-mcp-proxy --help did not print usage");
}

execFileSync(vetoBin, ["init"], { cwd: appDir, stdio: ["ignore", "inherit", "inherit"] });
if (!existsSync(join(appDir, "veto", "veto.config.yaml"))) {
  throw new Error("base veto init did not write veto/veto.config.yaml");
}

execFileSync(process.execPath, ["--input-type=module", "-e", `
  import assert from "node:assert/strict";
  import { runCli } from "veto-sdk/cli-runner";
  import * as cli from "veto-sdk/cli";
  import { toAnthropic, toGoogleTool, toOpenAI } from "veto-sdk/providers";
  import { validatePolicyIR } from "veto-sdk/rules";
  assert.equal(typeof runCli, "function");
  assert.ok(Object.keys(cli).length > 0);
  for (const convert of [toAnthropic, toGoogleTool, toOpenAI]) assert.equal(typeof convert, "function");
  validatePolicyIR({ version: "1.0", rules: [] });
  assert.throws(() => validatePolicyIR({ rules: "none" }), /Invalid policy document/);
`], { cwd: appDir, stdio: "inherit" });

const sdk = await import(pathToFileURL(join(appDir, "node_modules", "veto-sdk", "dist", "index.js")));
const local = sdk.Veto.local({
  bundle: {
    rules: [
      {
        id: "deny-large-wire",
        name: "Deny large wire transfer",
        enabled: true,
        severity: "critical",
        action: "block",
        tools: ["wire_transfer"],
        conditions: [
          {
            field: "arguments.amount",
            operator: "greater_than",
            value: 1000,
          },
        ],
      },
    ],
  },
  logLevel: "silent",
});

const denied = await local.validate("wire_transfer", { amount: 2500 });
if (denied.decision !== "deny") {
  throw new Error(`expected deny decision, got ${denied.decision}`);
}

const allowed = await local.validate("wire_transfer", { amount: 25 });
if (allowed.decision !== "allow") {
  throw new Error(`expected allow decision, got ${allowed.decision}`);
}

if (typeof sdk.protect !== "function") {
  throw new Error("root protect export is missing");
}
