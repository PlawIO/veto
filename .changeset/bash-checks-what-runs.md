---
"veto-bash": patch
---

`veto-bash` checks the command that bash really runs, in whatever order its options come, and a startup file passed with `--rcfile` or `--init-file`. Before, `bash -c -e "COMMAND"` got a blocked command past it. A rule about `arguments.scriptPath` now matches however the path is written, such as `./jobs/run.sh` or `jobs//run.sh`. With an API key it now asks Veto Cloud about every command, so limits on repeated calls and an emergency stop take effect right away. To reuse cloud's answers as before, pass `--cache-ttl 60`.
