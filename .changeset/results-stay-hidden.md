---
"veto-sdk": minor
"@veto/python-release": minor
---

Rules for results now find and hide text wherever it is. In Python, a rule for the whole result only worked when a tool returned plain text. In a dict, a list, a dataclass or a Pydantic model it hid and blocked nothing, and a rule for one field only worked in a dict. In TypeScript, `contains` found nothing when a tool returned a list, and `matches` hid text only when it had the same capital letters as the pattern. In both languages a field's name now counts as the label of its value, so a pattern for `MRN: 00123456` also finds a field `mrn`, and an email address used as a field's name is hidden too. A number stays readable unless the rule names its field or the pattern names its label. What your tool returned doesn't change, only the copy your agent gets. Veto holds back a result when it can't read it, or can't hide everything a rule found in it. Before, TypeScript could return one with nothing hidden, such as a raw response from `axios`. In Python, `log` and `shadow` mode now only warn about a result that a `block` rule would stop.
