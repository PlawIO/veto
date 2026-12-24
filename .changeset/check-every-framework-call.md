---
"veto-sdk": minor
"@veto/python-release": minor
---

`wrap()`, `protect()` and the framework helpers now check every tool that runs in your program with LangChain, LangGraph, OpenAI Agents, Claude Agent SDK or Google ADK in both languages, with Vercel AI SDK or Mastra in TypeScript, and with CrewAI, Pydantic AI or AutoGen in Python. Before, some of these could run a tool without asking Veto. In strict mode, wrapping a tool that Veto can't check raises an error.
