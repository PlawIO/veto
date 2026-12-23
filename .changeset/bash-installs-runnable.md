---
"veto-bash": patch
---

`veto-bash` runs after `npm install`. Before, its native program was packed without permission to run, so every command failed with `EACCES`.
