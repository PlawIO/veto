---
"veto-sdk": minor
"veto-cli": minor
---

`veto learn` writes rules that Veto can load. Before, it used a format Veto can't read, so Veto refused every call once the file was in your rules folder. Delete a `learned.yaml` from an earlier version and run `veto learn` again. An argument that isn't always the same kind of value, such as a number in one call and text in the next, no longer gets a limit that calls like those would break.
