---
"veto-sdk": minor
"veto-cli": patch
"@veto/python-release": minor
---

In strict mode `veto intercept` now blocks answers it can't check: one over the buffer limit, one cut off before its end, or one whose tool arguments aren't valid JSON. A request with tools for an endpoint it can't check, such as OpenAI's Responses API, gets a 400 that says so. It also reads custom tools and the older `function_call` format.
