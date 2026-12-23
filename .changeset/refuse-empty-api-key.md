---
"veto-sdk": minor
---

`protect()` now refuses when you pass an API key that is empty, and `Veto.init()` refuses when there is neither a key nor local rules. Before, both let calls through.
