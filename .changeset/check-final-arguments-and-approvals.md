---
"veto-sdk": minor
"@veto/python-release": minor
---

Rules now check the arguments your tool will get, including changes made by a custom validator, and a call that needs approval no longer runs without one. One case is left: in Python, with the LangChain middleware or tool node, rules see the value your validator sets, but not what the tool's schema then makes of it. In strict mode, a decision from a validator that Veto doesn't know, such as `block` instead of `deny`, refuses the call. Before, the tool ran.
