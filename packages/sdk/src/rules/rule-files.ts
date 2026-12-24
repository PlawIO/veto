/**
 * Reads the config and the rule files of a veto/ folder.
 *
 * Nothing here is skipped quietly. Whatever can't be used comes back as a
 * sentence that names the file and says how to fix it.
 *
 * @module rules/rule-files
 */

import { lstatSync, readFileSync, readdirSync, realpathSync, statSync } from 'node:fs';
import { extname, isAbsolute, join, relative, sep } from 'node:path';
import type { Logger } from '../utils/logger.js';
import { resolvePolicyPackExtends } from './policy-packs.js';
import {
  findPolicyProblems,
  findRuleProblems,
  findUnappliedSettings,
  keepUsableRules,
  type RuleProblems,
} from './rule-problems.js';
import type { OutputRule, Rule } from './types.js';

type ParseYaml = (content: string) => unknown;

const HOW_TO_HAVE_NO_RULES = 'If you want none, add a .yaml file there with version: "1.0" and rules: [].';

interface RuleFile extends Omit<RuleProblems, 'isMalformed'> {
  rules: Rule[];
  outputRules: OutputRule[];
  /** True when the file holds output rules, or when Veto can't tell. */
  mayHoldOutputRules: boolean;
}

/** Has one sentence for each file or folder that can't be used. */
export interface LoadedRuleFiles extends Omit<RuleProblems, 'isMalformed'> {
  rules: Rule[];
  outputRules: OutputRule[];
  /** Problems in files without output rules. They don't matter when Veto Cloud holds the rules for calls. */
  inputProblems: string[];
  sourceFiles: string[];
  /** Says why there was no rule file to read. Fine only when a server holds the rules. */
  noRuleFiles?: string;
}

interface FoundFiles {
  ruleFiles: string[];
  otherFiles: string[];
  problems: string[];
}

/** The path as the person who has to fix the file would write it. */
function displayPath(path: string): string {
  const fromHere = relative(process.cwd(), path);
  return fromHere === '' || fromHere.startsWith('..') || isAbsolute(fromHere) ? path : fromHere;
}

function errorCode(error: unknown): string | undefined {
  return (error as NodeJS.ErrnoException | undefined)?.code;
}

function describeReadError(path: string, error: unknown): string {
  const name = displayPath(path);
  switch (errorCode(error)) {
    case 'ENOENT':
      return isLink(path)
        ? `${name} is a link to something that isn't there.`
        : `${name} doesn't exist.`;
    case 'EACCES':
    case 'EPERM':
      return `${name} can't be read: Veto has no permission.`;
    case 'ENOTDIR':
      return `${name} isn't a folder.`;
    default:
      return `${name} can't be read: ${error instanceof Error ? error.message : String(error)}`;
  }
}

function isLink(path: string): boolean {
  try {
    return lstatSync(path).isSymbolicLink();
  } catch {
    return false;
  }
}

function describeYamlError(error: unknown): string {
  const [firstLine] = (error instanceof Error ? error.message : String(error)).split('\n');
  return `isn't valid YAML: ${firstLine.replace(/:$/, '')}.`;
}

async function loadYamlParser(): Promise<ParseYaml> {
  try {
    return (await import('yaml')).parse as ParseYaml;
  } catch (error) {
    throw new Error(
      'Veto needs the `yaml` package to read its config and rule files. Install it with `npm install yaml`.',
      { cause: error }
    );
  }
}

/** Reads veto.config.yaml. Returns undefined when there is none, and throws when it can't be used. */
export async function readConfigFile(path: string): Promise<Record<string, unknown> | undefined> {
  let content: string;
  try {
    content = readFileSync(path, 'utf-8');
  } catch (error) {
    if (errorCode(error) === 'ENOENT' && !isLink(path)) return undefined;
    throw new Error(`Veto can't start. ${describeReadError(path, error)}`, { cause: error });
  }

  return parseConfig(content, path, await loadYamlParser());
}

/** Says which settings in veto.config.yaml look like rules but aren't read, so the rules in them wouldn't apply. */
export function findConfigProblems(config: Record<string, unknown>, path: string): string[] {
  const problems: string[] = [];
  const { rules } = config;
  const name = displayPath(path);

  if (Array.isArray(rules)) {
    problems.push(`${name}: "rules" can't be a list here. Move the rules to a .yaml file in the rules folder.`);
  } else if (rules !== null && rules !== undefined && typeof rules !== 'object') {
    problems.push(`${name}: "rules" has to be a group of settings, such as directory: "./rules".`);
  } else {
    for (const key of Object.keys(rules ?? {})) {
      if (key === 'directory' || key === 'recursive') continue;
      problems.push(`${name}: "rules.${key}" isn't a setting. Veto reads rules.directory and rules.recursive.`);
    }
  }

  for (const key of ['packs', 'pack', 'extends']) {
    if (config[key] === undefined) continue;
    problems.push(`${name}: "${key}" isn't read here. Add a file with version: "1.0" and extends: "@veto/..." to the rules folder.`);
  }
  return problems;
}

/** Reads the text of a veto.config.yaml. Throws when it can't be used. */
export function parseConfig(content: string, path: string, parseYaml: ParseYaml): Record<string, unknown> {
  let config: unknown;
  try {
    config = parseYaml(content);
  } catch (error) {
    throw new Error(`Veto can't start. ${displayPath(path)} ${describeYamlError(error)}`, { cause: error });
  }

  if (config === null || config === undefined) return {};
  if (typeof config !== 'object' || Array.isArray(config)) {
    throw new Error(`Veto can't start. ${displayPath(path)} must hold settings such as mode: "strict".`);
  }
  return config as Record<string, unknown>;
}

/**
 * Emacs leaves `.#name` links next to a file that is being edited, and macOS
 * leaves `._name` files next to a file it copied. Neither is ever a rule file.
 */
function isLeftover(entry: string): boolean {
  return entry.startsWith('.#') || entry.startsWith('._');
}

function isYamlFile(entry: string): boolean {
  return ['.yaml', '.yml'].includes(extname(entry).toLowerCase());
}

/** The settings files that `veto init` writes. They sit next to the rules when rules.directory is ".". */
function isSettingsFile(entry: string): boolean {
  return entry === 'veto.config.yaml' || entry === 'mcp.config.yaml';
}

function looksLikeRuleFile(entry: string): boolean {
  return /\.ya?ml\.|\.json$/i.test(entry);
}

function findRuleFiles(rulesDir: string, recursive: boolean): FoundFiles {
  const found: FoundFiles = { ruleFiles: [], otherFiles: [], problems: [] };
  const seen = new Set<string>();

  const visit = (dir: string): void => {
    let entries: string[];
    try {
      const real = realpathSync(dir);
      const root = seen.values().next().value;
      if (seen.has(real) || root?.startsWith(real + sep)) return;
      seen.add(real);
      entries = readdirSync(dir).sort();
    } catch (error) {
      found.problems.push(describeReadError(dir, error));
      return;
    }

    for (const entry of entries) {
      if (isLeftover(entry) || isSettingsFile(entry)) continue;
      const path = join(dir, entry);
      let stat;
      try {
        stat = statSync(path);
      } catch (error) {
        if (isYamlFile(entry) || extname(entry) === '') found.problems.push(describeReadError(path, error));
        continue;
      }

      if (stat.isDirectory()) {
        if (recursive) visit(path);
      } else if (isYamlFile(entry)) {
        found.ruleFiles.push(path);
      } else {
        found.otherFiles.push(entry);
      }
    }
  };

  visit(rulesDir);
  return found;
}

function describeNoRuleFiles(rulesDir: string, otherFiles: string[]): string {
  const name = displayPath(rulesDir);
  const others = otherFiles.length > 0
    ? ` It has ${otherFiles.slice(0, 3).join(', ')}, but Veto only reads files ending in .yaml or .yml.`
    : ' Veto reads files ending in .yaml or .yml.';
  return `${name} has no rule files.${others} ${HOW_TO_HAVE_NO_RULES}`;
}

/** Says whether a file holds policy tests and nothing that Veto has to apply. */
function hasOnlyTests(document: Record<string, unknown>): boolean {
  return typeof document.suite === 'string' && Array.isArray(document.tests)
    && ['rules', 'output_rules', 'extends', 'action'].every((key) => document[key] === undefined);
}

/** Reads one rule file. Returns undefined for a file that holds only policy tests. */
function readRuleFile(path: string, parseYaml: ParseYaml, logger: Logger): RuleFile | undefined {
  let mayHoldOutputRules = true;
  const rejected = (...problems: string[]): RuleFile => (
    { rules: [], outputRules: [], problems, localProblems: [], mayHoldOutputRules }
  );

  let content: string;
  try {
    content = readFileSync(path, 'utf-8');
  } catch (error) {
    return rejected(describeReadError(path, error));
  }

  let parsed: unknown;
  try {
    parsed = parseYaml(content);
  } catch (error) {
    mayHoldOutputRules = content.includes('output_rules');
    return rejected(`${displayPath(path)} ${describeYamlError(error)}`);
  }

  mayHoldOutputRules = false;

  const inFile = (problems: string[]): string[] => problems.map((problem) => `${displayPath(path)}: ${problem}`);
  const checked = (rules: unknown, outputRules: unknown, found: RuleProblems): RuleFile => ({
    ...(found.isMalformed ? { rules: [], outputRules: [] } : keepUsableRules(rules, outputRules)),
    problems: inFile(found.problems),
    localProblems: inFile(found.localProblems),
    mayHoldOutputRules,
  });

  if (parsed === null || parsed === undefined) {
    return rejected(...inFile(['The file is empty. Add your rules, or write version: "1.0" and rules: [] if you want none.']));
  }
  if (typeof parsed !== 'object') {
    return rejected(...inFile(["This isn't a list of rules."]));
  }

  const document = parsed as Record<string, unknown>;
  if (hasOnlyTests(document)) return undefined;

  const isSingleRule = !Array.isArray(parsed) && 'id' in document && !('rules' in document) && !('output_rules' in document);
  if (Array.isArray(parsed) || isSingleRule) {
    const rules = Array.isArray(parsed) ? parsed : [parsed];
    return checked(rules, [], findRuleProblems(rules));
  }

  mayHoldOutputRules = document.extends !== undefined || document.output_rules !== undefined;
  let policy = document;
  if (document.extends !== undefined) {
    try {
      policy = resolvePolicyPackExtends(document, displayPath(path), parseYaml);
    } catch (error) {
      return rejected(...inFile([error instanceof Error ? error.message : String(error)]));
    }
    mayHoldOutputRules = Array.isArray(policy.output_rules) && policy.output_rules.length > 0;
  }

  const found = findPolicyProblems(policy);
  const { own, fromPack } = findUnappliedSettings(document, policy);
  for (const warning of fromPack) logger.warn(warning);
  return checked(policy.rules, policy.output_rules, { ...found, problems: [...found.problems, ...own] });
}

/** The first problem of a file, and how many more it has. */
function summarize([first, ...rest]: string[]): string[] {
  if (first === undefined) return [];
  return [rest.length > 0 ? `${first} (${rest.length} more in this file)` : first];
}

/** Reads every rule file in the folder. Rules that can't be used are left out. */
export async function loadRuleFiles(
  rulesDir: string,
  recursive: boolean,
  logger: Logger
): Promise<LoadedRuleFiles> {
  const loaded: LoadedRuleFiles = {
    rules: [], outputRules: [], sourceFiles: [], problems: [], inputProblems: [], localProblems: [],
  };

  try {
    statSync(rulesDir);
  } catch (error) {
    if (errorCode(error) === 'ENOENT' && !isLink(rulesDir)) {
      return { ...loaded, noRuleFiles: `${displayPath(rulesDir)} doesn't exist. ${HOW_TO_HAVE_NO_RULES}` };
    }
    return { ...loaded, problems: [describeReadError(rulesDir, error)] };
  }

  const { ruleFiles, otherFiles, problems } = findRuleFiles(rulesDir, recursive);
  loaded.problems = problems;
  logger.debug('Found rule files', { count: ruleFiles.length });

  const parseYaml = ruleFiles.length > 0 ? await loadYamlParser() : undefined;
  for (const path of ruleFiles) {
    const file = readRuleFile(path, parseYaml!, logger);
    if (!file) continue;

    loaded.sourceFiles.push(path);
    (file.mayHoldOutputRules ? loaded.problems : loaded.inputProblems).push(...summarize(file.problems));
    loaded.localProblems.push(...summarize(file.localProblems));
    loaded.rules.push(...file.rules);
    loaded.outputRules.push(...file.outputRules);
    logger.debug('Loaded rules from file', {
      path,
      count: file.rules.length,
      outputCount: file.outputRules.length,
    });
  }

  if (loaded.sourceFiles.length === 0 && problems.length === 0) {
    return { ...loaded, noRuleFiles: describeNoRuleFiles(rulesDir, otherFiles) };
  }

  const ignored = otherFiles.filter(looksLikeRuleFile);
  if (ignored.length > 0) {
    logger.warn(`Veto only reads rule files ending in .yaml or .yml, so it ignores ${ignored.join(', ')}.`);
  }
  return loaded;
}
