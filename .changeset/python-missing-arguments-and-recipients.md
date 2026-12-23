---
"@veto/python-release": patch
---

`not_equals` and `not_in` apply again when the call leaves the argument out, and `length_greater_than` counts the addresses in a string such as `"a@example.com, b@example.com"` again instead of its letters. Both work as in 0.15.3.
