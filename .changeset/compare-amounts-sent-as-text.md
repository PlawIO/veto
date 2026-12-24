---
"veto-sdk": minor
"@veto/python-release": minor
---

A rule with a limit, such as `greater_than`, now also checks a number sent as text, such as `"12000"`. When Veto can't read the value as a number, as with `"12,000"`, the rule applies and the reason says so. Before, both got through. This also counts in `log` and `shadow` mode, for budgets in TypeScript, and for number limits set in Veto Cloud.
