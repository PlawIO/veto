---
"veto-sdk": minor
"@veto/python-release": minor
---

Strict mode now refuses every tool call when Veto can't use your rules, and names the file and what to fix. This covers a missing or empty rules folder, a file that can't be read or has no `version`, a rule with a mistake in it, such as an unknown action or `"*"` as a tool name, and rules or packs written in `veto.config.yaml`, where Veto never read them. Before, Veto skipped the file and let the calls through. If you want no rules, add a file with `version: "1.0"` and `rules: []`. In `log` and `shadow` mode tools keep running and the startup log shows the problem.
