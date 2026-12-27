# create-veto-app

Starts a new TypeScript app with [Veto](https://github.com/PlawIO/veto) in front of its tools. Veto checks every tool call your AI agent makes against rules you write.

```bash
npm create veto-app@latest my-agent -- --yes
cd my-agent
npm install
npm run dev
```

The app has one tool, `read_file`, and calls it once. Veto allows the call, and you see the result.

## See Veto stop a call

The starter rules keep `read_file` out of `/etc`. In `src/index.ts`, ask for a file in there:

```ts
const result = await readFile.handler({ path: "/etc/passwd" });
```

Run the app again. The last line shows the reason:

```text
Veto denied read_file: Tool call denied: read_file - Prevent access to sensitive system directories
```

## Make it yours

- **`src/index.ts`** holds your tools. Put your own code in `handler`.
- **`veto/rules/defaults.yaml`** holds the rules. The [rule format](https://docs.veto.so/docs/rules/yaml-format) shows how to write one.
- **`--pack coding-agent`** starts from [rules for one kind of agent](https://docs.veto.so/docs/rules/policy-packs) instead of the starter rules.

With pnpm, run `pnpm create veto-app@latest my-agent --yes`. With Bun, `bun create veto-app@latest my-agent --yes`. To add Veto to an app you already have, follow the [Quick start](https://docs.veto.so/docs/getting-started/quick-start).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
