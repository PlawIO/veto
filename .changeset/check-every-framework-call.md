---
"veto-sdk": minor
"@veto/python-release": minor
---

`wrap()`, `protect()` and the framework helpers now check every tool call made by LangChain, LangGraph, OpenAI Agents, Claude Agent SDK and Google ADK in both languages, by Vercel AI SDK and Mastra in TypeScript, and by CrewAI, Pydantic AI and AutoGen in Python. Before, some of these could run a tool without asking Veto. In strict mode, wrapping a tool that Veto can't check raises an error.
