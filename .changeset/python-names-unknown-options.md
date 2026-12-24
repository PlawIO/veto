---
"@veto/python-release": minor
---

In strict mode `protect()` raises a `TypeError` for an option it doesn't know, such as `rule` instead of `rules`. Before, it ignored the option and the rules in it.
