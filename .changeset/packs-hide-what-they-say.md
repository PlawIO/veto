---
"veto-sdk": minor
"@veto/python-release": minor
---

The built-in rule sets now hide what they say they hide, and you may notice it without changing anything. When you have no rules of your own, `protect()` picks rule sets by the names of your tools. An agent with a tool called `query_database` gets `@veto/data-access`, so it no longer sees email addresses and social security numbers in results. With `@veto/communication` it no longer sees US phone numbers. Both sets were meant to do this, but a mistake in their patterns meant they hid nothing. To keep emails readable, extend the set in a rule file of your own and repeat the rule `data-access-redact-email` there with its name, its action and `enabled: false`. `@veto/soc2-lite` now also hides keys it knows by their first letters, such as `ghp_`, and a whole private key instead of only its first line. `@veto/hipaa-lite` also hides patient IDs, dates of birth and social security numbers that have a field of their own.
