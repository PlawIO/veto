---
"veto-bash": patch
---

`veto-bash` now refuses every command when it can't use your local rules, and says which file to fix. This covers a missing or empty rules folder, a file it can't read, and a rule for `bash` with an action, operator, pattern or field it doesn't support. Before, it often ran the command. If you want no local rules, add a file with `version: "1.0"` and `rules: []`.

With `mode: log` or `mode: shadow` it prints the problem and runs the command. A file it couldn't read used to stop every command there. Rules it can use still stop commands in every mode, as before, and now catch more: it reads rule files behind a link, ignores capitals like the SDKs do, and applies `not_equals` and `not_in` when the field is missing.
