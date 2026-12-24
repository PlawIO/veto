#!/usr/bin/env node

import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, relative } from "node:path";

const ROOT = process.cwd();
const WORKFLOW_DIR = ".github/workflows";
const RELEASE_WORKFLOW = `${WORKFLOW_DIR}/release.yml`;
const PACKAGE_DIR = "packages";
const BANNED_INSTALL_HOOKS = new Set(["preinstall", "install", "postinstall"]);
const EXPECTED_REPOSITORY = "https://github.com/PlawIO/veto";
const OTHER_LOCKFILES = [
  "package-lock.json",
  "npm-shrinkwrap.json",
  "yarn.lock",
  "bun.lock",
  "bun.lockb",
  "deno.lock",
];

const failures = [];

function fail(message) {
  failures.push(message);
}

function readText(path) {
  return readFileSync(join(ROOT, path), "utf8");
}

function readJson(path) {
  return JSON.parse(readText(path));
}

function listWorkspacePackageJsons() {
  const packagesRoot = join(ROOT, PACKAGE_DIR);
  const workspacePackages = readdirSync(packagesRoot, { withFileTypes: true })
    .filter((entry) => entry.isDirectory())
    .map((entry) => join(PACKAGE_DIR, entry.name, "package.json"))
    .filter((path) => existsSync(join(ROOT, path)))
    .sort();

  return ["package.json", ...workspacePackages];
}

function checkReleaseWorkflow() {
  const workflow = readText(RELEASE_WORKFLOW);
  const forbiddenPatterns = [
    [/\bTWINE_[A-Z_]+\b/, "twine credential env"],
    [/\btwine\s+upload\b/, "twine token upload"],
    [/secrets\.VETO_PAT\b/, "long-lived GitHub PAT"],
    [/\b(?:NPM_TOKEN|NODE_AUTH_TOKEN)\s*:/, "npm token environment variable"],
  ];

  for (const [pattern, label] of forbiddenPatterns) {
    if (pattern.test(workflow)) {
      fail(`${RELEASE_WORKFLOW}: remove ${label}; release publishing must use OIDC.`);
    }
  }

  const requiredPatterns = [
    [/runs-on:\s*ubuntu-24\.04/g, "GitHub-hosted release runners"],
    [/node-version:\s*24/g, "Node 24 for npm trusted publishing"],
    [/id-token:\s*write/g, "OIDC id-token permission"],
    [/NPM_CONFIG_PROVENANCE:\s*"true"/g, "npm provenance config"],
    [/pypa\/gh-action-pypi-publish@/g, "PyPI publishing action"],
    [/github\.ref == 'refs\/heads\/master'/g, "protected master ref guard"],
    [/smoke:release-artifacts/g, "package smoke installs before release publish"],
  ];

  for (const [pattern, label] of requiredPatterns) {
    if (!pattern.test(workflow)) {
      fail(`${RELEASE_WORKFLOW}: missing ${label}.`);
    }
  }

  if (/runs-on:\s*blacksmith-/g.test(workflow)) {
    fail(`${RELEASE_WORKFLOW}: release publishing must not run on non-GitHub-hosted runners.`);
  }
}

// A tag can be moved to other code. A commit can't.
function checkPinnedActions() {
  for (const name of readdirSync(join(ROOT, WORKFLOW_DIR)).filter((file) => /\.ya?ml$/.test(file))) {
    const path = `${WORKFLOW_DIR}/${name}`;
    for (const [, action] of readText(path).matchAll(/^\s*(?:-\s*)?uses:\s*["']?([^\s"'#]+)/gm)) {
      if (!action.startsWith("./") && !/@[0-9a-f]{40}$/.test(action)) {
        fail(`${path}: pin ${action} to a full commit SHA.`);
      }
    }
  }
}

function checkPackageManifest(path) {
  const manifest = readJson(path);
  const scripts = manifest.scripts ?? {};

  for (const hook of BANNED_INSTALL_HOOKS) {
    if (Object.hasOwn(scripts, hook)) {
      fail(`${path}: remove install-time script "${hook}".`);
    }
  }

  if (manifest.publishConfig?.provenance === false) {
    fail(`${path}: publishConfig.provenance must not be false.`);
  }

  if (manifest.private === true) {
    return;
  }

  for (const name of OTHER_LOCKFILES) {
    const lockfile = join(dirname(path), name);
    if (existsSync(join(ROOT, lockfile))) {
      fail(
        `${lockfile}: remove it. With it, changesets doesn't publish this package with pnpm, and its workspace: dependencies can't be installed from npm.`
      );
    }
  }

  // npm 11 publish removes bin entries with a leading ./ instead of normalizing them.
  const bins = typeof manifest.bin === "string" ? [manifest.bin] : Object.values(manifest.bin ?? {});
  for (const bin of bins) {
    if (bin.startsWith("./")) {
      fail(`${path}: bin path ${bin} must omit the leading ./ for npm 11 publishing.`);
    }
  }

  const repository = manifest.repository;
  if (!repository || repository.url !== EXPECTED_REPOSITORY) {
    fail(`${path}: public workspace packages must declare repository.url=${EXPECTED_REPOSITORY}.`);
  }

  if (!repository?.directory) {
    fail(`${path}: public workspace packages must declare repository.directory.`);
  }

  if (manifest.publishConfig?.provenance !== true) {
    fail(`${path}: public workspace packages must set publishConfig.provenance=true.`);
  }
}

function main() {
  const rootManifest = readJson("package.json");
  if (rootManifest.scripts?.["smoke:release-artifacts"] !== "node scripts/smoke-release-artifacts.mjs") {
    fail("package.json: missing smoke:release-artifacts script.");
  }

  checkReleaseWorkflow();
  checkPinnedActions();

  for (const path of listWorkspacePackageJsons()) {
    checkPackageManifest(path);
  }

  if (failures.length > 0) {
    console.error("Release supply-chain checks failed:");
    for (const message of failures) {
      console.error(`- ${message}`);
    }
    process.exit(1);
  }

  const packageCount = listWorkspacePackageJsons().length;
  console.log(
    `Release supply-chain checks passed for ${relative(ROOT, join(ROOT, RELEASE_WORKFLOW))} and ${packageCount} package manifests.`
  );
}

main();
