---
"@veto/python-release": patch
---

In a tool with a Pydantic `HttpUrl` parameter, a rule about a web address now matches with or without the slash at the end. Pydantic adds that slash, so a rule that blocks `https://bank.example` used to miss that address.
