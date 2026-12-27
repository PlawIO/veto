---
"veto-sdk": minor
"veto-cli": minor
---

A new rule no longer replaces an earlier one. A second `veto policy generate` for the same tool used to overwrite the first rule. Now it's saved beside it, for example as `issue-refund-2.generated.yaml`, and both apply. To replace a file, name it with `--save`. `veto compile` into a folder, Studio and `veto agent policy add` keep earlier files too. `veto policy generate`, `veto policy apply`, `veto agent policy add` and the interactive prompt now save in the folder your config names under `rules.directory`. Before, they always used `veto/rules`, where Veto might not look.
