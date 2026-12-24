---
"veto-sdk": minor
"@veto/python-release": minor
---

When LangChain middleware changes a call after Veto checked it, Veto now checks the call again. That includes a reviewer's edit in LangChain's human-in-the-loop middleware. Before, a reviewer could raise an amount past your limit without Veto noticing, if Veto came first in the list of middleware.
