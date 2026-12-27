---
"veto-sdk": patch
"veto-cli": patch
"create-veto-app": minor
"@veto/python-release": patch
---

Veto no longer offers its hosted version, which closes on March 1, 2027. `veto init` and `create-veto-app` only mention it when you pass `--cloud` or `--api-key`, the starter app has a `.env.example` only then, and error messages no longer suggest a key. A key you already have works until that day, with the same commands and options.
