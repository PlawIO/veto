---
"veto-sdk": patch
---

The OpenClaw hooks read a call's arguments from `params`, where OpenClaw puts them, and return the reason as `blockReason`. Before, a rule about an argument never matched.
