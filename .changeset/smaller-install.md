---
"veto-sdk": patch
"veto-cli": patch
---

Installing `veto-cli` now brings 54 packages instead of 137, and 37 MB instead of 176. `npm audit` finds no known problem in them. It used to list 33, because the command came with a screen library it never drew with, and with an old version of `zod`. `--renderer opentui` is still accepted and opens the usual screen.
