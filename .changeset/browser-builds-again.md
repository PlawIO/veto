---
"veto-sdk": patch
---

The browser version can be built again. Since 2.3.0, build tools such as Vite and esbuild stopped with an error, because it loaded code that only runs on a server. That also happened to front-end code that imports `veto-sdk`. Limits on how often a tool runs now work in the browser as well: a rule with `action: block` and `rate_limits` stopped every call there, and now stops only the calls over the limit. Two limits on one tool no longer share a count.
