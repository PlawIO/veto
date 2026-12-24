---
"@veto/python-release": minor
---

When one rule asks for approval and another blocks the same call, `guard()` now answers `deny` instead of `require_approval`. A `requires` rule no longer counts a call that `guard()` sent for approval, until your program records that it ran with `log_tool_execution()`.
