---
"veto-bash": patch
---

`veto-bash` now refuses every command when it can't use your local rules, and says which file to fix. This covers a missing or empty rules folder, a file it can't read, and a rule for `bash` with an action, operator or pattern it doesn't support. Before, it ran the command. Rule files behind a link are read, and text is compared whatever its case, as in the SDKs. If you want no local rules, add a file with `version: "1.0"` and `rules: []`.
