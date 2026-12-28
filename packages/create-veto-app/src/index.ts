import { mkdir, readdir, stat, writeFile } from 'node:fs/promises';
import { basename, dirname, resolve } from 'node:path';
import { init } from 'veto-sdk/cli';
import {
  getBuiltInPolicyPackNames,
  normalizePolicyPackName,
  resolveBuiltInPolicyPackPath,
} from 'veto-sdk/rules';

export type CreateVetoAppTemplate = 'node-ts';

export interface ScaffoldCreateVetoAppOptions {
  projectDir: string;
  template?: CreateVetoAppTemplate;
  pack?: string;
  cloud?: boolean;
  apiKey?: string;
  noInstall?: boolean;
}

export interface ScaffoldCreateVetoAppResult {
  targetDir: string;
  projectName: string;
  template: CreateVetoAppTemplate;
  pack?: string;
  createdFiles: string[];
  nextSteps: string[];
}

interface FileTemplate {
  path: string;
  content: string;
}

const LOCKFILES = [
  'package-lock.json',
  'npm-shrinkwrap.json',
  'pnpm-lock.yaml',
  'yarn.lock',
  'bun.lock',
  'bun.lockb',
];

function normalizeTemplate(template: string | undefined): CreateVetoAppTemplate {
  const selectedTemplate = template ?? 'node-ts';
  if (selectedTemplate !== 'node-ts') {
    throw new Error(`Unsupported template "${selectedTemplate}". Supported templates: node-ts.`);
  }
  return selectedTemplate;
}

function normalizeOptionalPack(pack: string | undefined): string | undefined {
  if (!pack || pack === 'none' || pack === 'default') {
    return undefined;
  }

  const normalizedPack = normalizePolicyPackName(pack);
  resolveBuiltInPolicyPackPath(normalizedPack);
  return normalizedPack;
}

function trimEdgeHyphens(value: string): string {
  let start = 0;
  let end = value.length;

  while (start < end && value[start] === '-') {
    start += 1;
  }

  while (end > start && value[end - 1] === '-') {
    end -= 1;
  }

  return value.slice(start, end);
}

function toPackageName(projectName: string): string {
  const normalized = trimEdgeHyphens(
    projectName
      .trim()
      .toLowerCase()
      .replace(/[^a-z0-9._-]+/g, '-')
  );
  return normalized || 'veto-agent';
}

function createPackageJson(projectName: string): string {
  return `${JSON.stringify({
    name: toPackageName(projectName),
    version: '0.1.0',
    private: true,
    type: 'module',
    scripts: {
      dev: 'tsx src/index.ts',
      build: 'tsc',
      start: 'node dist/index.js',
    },
    dependencies: {
      'veto-sdk': 'latest',
    },
    devDependencies: {
      '@types/node': '^20.10.0',
      tsx: '^4.7.0',
      typescript: '^5.3.0',
    },
    engines: {
      node: '>=18.0.0',
    },
  }, null, 2)}\n`;
}

function createReadme(projectName: string, pack: string | undefined): string {
  const packLine = pack
    ? ` It starts from \`${pack}\`. That's a starting point, not proof that you meet a standard.`
    : '';

  return `# ${projectName}

A small TypeScript app with [Veto](https://docs.veto.so) in front of its tools.

\`\`\`bash
npm install
npm run dev      # run it while you work on it
npm run build    # compile it to dist/
npm start        # run what you compiled
\`\`\`

- **\`src/index.ts\`** holds the tools. Put your own code in \`handler\`.
- **\`veto/rules/defaults.yaml\`** holds the rules that Veto checks each call against.${packLine} The [rule format](https://docs.veto.so/docs/rules/yaml-format) shows how to write one.
- **Keep keys and passwords out of git.** \`.env\` is already ignored.
`;
}

function createGitignore(hasInlineApiKey: boolean): string {
  const entries = [
    'node_modules',
    'dist',
    '.env',
    'veto/.env',
    'veto/*.local.yaml',
  ];

  if (hasInlineApiKey) {
    entries.push('veto/veto.config.yaml');
  }

  return `${entries.join('\n')}\n`;
}

function createEnvExample(): string {
  return `# For the hosted version of Veto, which closes on March 1, 2027.
# VETO_API_KEY=veto_...
`;
}

function createTsconfig(): string {
  return `${JSON.stringify({
    compilerOptions: {
      target: 'ES2022',
      module: 'NodeNext',
      moduleResolution: 'NodeNext',
      lib: ['ES2022'],
      outDir: 'dist',
      rootDir: 'src',
      strict: true,
      esModuleInterop: true,
      skipLibCheck: true,
      forceConsistentCasingInFileNames: true,
    },
    include: ['src/**/*.ts'],
  }, null, 2)}\n`;
}

function createSource(): string {
  return `import { ToolCallDeniedError, protect } from 'veto-sdk';

interface ReadFileArgs {
  path: string;
}

const tools = [
  {
    name: 'read_file',
    description: 'Read a local text file preview',
    schema: {
      type: 'object',
      properties: {
        path: { type: 'string' },
      },
      required: ['path'],
    },
    async handler(args: ReadFileArgs): Promise<{ path: string; preview: string }> {
      return {
        path: args.path,
        preview: 'Replace this handler with your real tool implementation.',
      };
    },
  },
];

async function main(): Promise<void> {
  const [readFile] = await protect(tools);

  try {
    const result = await readFile.handler({ path: './README.md' });
    console.log('Tool result:', result);
  } catch (error) {
    if (error instanceof ToolCallDeniedError) {
      console.error(\`Veto denied \${error.toolName}: \${error.message}\`);
      process.exitCode = 1;
      return;
    }

    throw error;
  }
}

main().catch((error: unknown) => {
  console.error(error instanceof Error ? error.message : String(error));
  process.exitCode = 1;
});
`;
}

function createNodeTsTemplates(
  projectName: string,
  pack: string | undefined,
  hasInlineApiKey: boolean,
  usesApiKey: boolean
): FileTemplate[] {
  return [
    { path: 'package.json', content: createPackageJson(projectName) },
    { path: 'README.md', content: createReadme(projectName, pack) },
    { path: '.gitignore', content: createGitignore(hasInlineApiKey) },
    ...(usesApiKey ? [{ path: '.env.example', content: createEnvExample() }] : []),
    { path: 'tsconfig.json', content: createTsconfig() },
    { path: 'src/index.ts', content: createSource() },
  ];
}

async function pathExists(path: string): Promise<boolean> {
  try {
    await stat(path);
    return true;
  } catch (error) {
    if (error && typeof error === 'object' && 'code' in error && error.code === 'ENOENT') {
      return false;
    }
    throw error;
  }
}

async function ensureTargetDirectory(targetDir: string): Promise<void> {
  if (await pathExists(targetDir)) {
    const targetStat = await stat(targetDir);
    if (!targetStat.isDirectory()) {
      throw new Error(`Target path exists and is not a directory: ${targetDir}`);
    }

    const entries = await readdir(targetDir);
    if (entries.length > 0) {
      throw new Error(`Target directory is not empty: ${targetDir}`);
    }
    return;
  }

  await mkdir(targetDir, { recursive: true });
}

async function writeTemplateFile(targetDir: string, template: FileTemplate): Promise<void> {
  const filePath = resolve(targetDir, template.path);
  await mkdir(dirname(filePath), { recursive: true });
  await writeFile(filePath, template.content, 'utf-8');
}

function createNextSteps(projectName: string): string[] {
  return [
    `cd ${projectName}`,
    'npm install',
    'npm run dev',
  ];
}

export function getPolicyPackChoices(): string[] {
  return ['none', 'default', ...getBuiltInPolicyPackNames()];
}

export async function scaffoldCreateVetoApp(
  options: ScaffoldCreateVetoAppOptions
): Promise<ScaffoldCreateVetoAppResult> {
  if (!options.projectDir || options.projectDir.trim() === '') {
    throw new Error('Project directory is required. Usage: create-veto-app <project-dir> --template node-ts --yes');
  }

  const template = normalizeTemplate(options.template);
  const targetDir = resolve(options.projectDir);
  const projectName = basename(targetDir) || 'veto-agent';
  const pack = normalizeOptionalPack(options.pack);
  const hasInlineApiKey = typeof options.apiKey === 'string' && options.apiKey.length > 0;
  const createdFiles: string[] = [];

  await ensureTargetDirectory(targetDir);

  const usesApiKey = options.cloud === true || hasInlineApiKey;
  const templates = createNodeTsTemplates(projectName, pack, hasInlineApiKey, usesApiKey);
  for (const fileTemplate of templates) {
    await writeTemplateFile(targetDir, fileTemplate);
    createdFiles.push(fileTemplate.path);
  }

  const initResult = await init({
    directory: targetDir,
    pack,
    cloud: options.cloud,
    apiKey: options.apiKey,
    quiet: true,
  });

  if (!initResult.success) {
    throw new Error(initResult.messages.join('\n') || 'Failed to initialize Veto files.');
  }

  createdFiles.push(...initResult.createdFiles);

  for (const lockfile of LOCKFILES) {
    if (await pathExists(resolve(targetDir, lockfile))) {
      throw new Error(`Scaffold unexpectedly created lockfile: ${lockfile}`);
    }
  }

  if (await pathExists(resolve(targetDir, 'node_modules'))) {
    throw new Error('Scaffold unexpectedly created node_modules.');
  }

  return {
    targetDir,
    projectName,
    template,
    pack,
    createdFiles,
    nextSteps: createNextSteps(projectName),
  };
}
