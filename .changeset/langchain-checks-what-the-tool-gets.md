---
"veto-sdk": minor
"@veto/python-release": minor
---

In LangChain and LangGraph, rules now see the values a tool gets after its schema fills in defaults and converts what the model wrote, and they still see what the model wrote. Before, a rule that blocks `production` missed it when the model left out an argument with that default. When a schema turns `prod` into `env-123`, a rule that allows only some values now has to allow both, and a limit applies to both. In Python, Veto Cloud is asked about both too, so someone may have to approve one call twice, and it counts twice toward a limit there. When the model writes one argument under two names, such as a Pydantic field and its alias, rules see the value the tool gets. Dates, paths, durations and similar values are compared as the model wrote them. In TypeScript, Veto Cloud, your own validators, output rules and the earlier calls in `blocked_by` and `requires` still get only what the model wrote. Veto reads a call with the tool's schema before LangChain does, so a check in the schema that passes only once, such as using up a code, now fails.
