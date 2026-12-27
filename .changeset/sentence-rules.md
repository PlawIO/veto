---
"veto-sdk": minor
"veto-cli": minor
---

`veto policy generate` now writes a rule only when it understands the whole sentence. Without a model, it used to leave out the part it didn't understand and write a rule anyway. "only allow emails to @company.com" allowed every address, "block rm -rf" blocked every command, and "allow refunds up to 100 dollars" stopped nothing. Now it saves nothing, exits with an error and names the part it doesn't understand. When it does write a rule, it says in plain words what the rule does and what it needs to work. The same goes for `veto compile`, `veto agent policy add`, Studio and the interactive prompt. If you made rules this way, try them with `veto guard check`. Put the sentence in single quotes: in double quotes, your shell turns `$500` into `00`, and our own examples got that wrong. Veto refuses an amount that arrives as `00` or `0`. `$1500` arrives as `500`, so there it saves the rule and warns you.
