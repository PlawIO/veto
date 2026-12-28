---
"veto-sdk": minor
"@veto/python-release": minor
---

`redact_arguments` for webhooks now works in Python. Before, Python ignored it and sent every value as it was. In both languages you can now name an argument at any depth: `number` hides every field with that name, and `card.number` only the one inside `card`. A setting that isn't true, false or a list of names, such as `redact_arguments: card`, now hides every argument and logs a warning. Before, it hid nothing.
