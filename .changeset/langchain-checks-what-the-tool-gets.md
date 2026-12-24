---
"veto-sdk": minor
"@veto/python-release": minor
---

In LangChain and LangGraph, rules now see the values a tool gets after its schema fills in defaults and converts what the model wrote, and they still see what the model wrote. Before, a rule that blocks `production` missed it when the model left out an argument with that default. Dates, paths, durations and similar values are compared as the model wrote them. In TypeScript, Veto Cloud and your own server get each call only as the model wrote it.
