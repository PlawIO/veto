---
"veto-sdk": minor
"@veto/python-release": minor
---

A tool runs only with the arguments Veto checked. If your program changes them while a call waits for approval, Veto refuses the call, because nobody approved what would run. If they change while Veto Cloud or a validator of your own is deciding, Veto checks the call again. Before, a transfer approved for $900 could run as $5,000. `log` and `shadow` mode still run these calls.
