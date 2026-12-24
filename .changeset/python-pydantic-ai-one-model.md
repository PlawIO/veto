---
"@veto/python-release": patch
---

In a Pydantic AI tool that takes one Pydantic model, a rule can now name the model's fields directly, such as `arguments.amount`. That is how the model writes them, and such a rule used to miss them.
