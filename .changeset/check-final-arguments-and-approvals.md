---
"veto-sdk": minor
"@veto/python-release": minor
---

Rules now check the arguments your tool will get, including changes made by a custom validator, and a call that needs approval no longer runs without one. In strict mode, a decision from a validator that Veto doesn't know, such as `block` instead of `deny`, refuses the call. Before, the tool ran.
