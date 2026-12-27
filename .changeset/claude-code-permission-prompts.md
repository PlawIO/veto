---
"veto-sdk": patch
"veto-cli": patch
---

`veto install claude-code` no longer turns off Claude Code's permission prompts. The hook approved every call your rules didn't stop, even in a project where Veto wasn't set up, so Claude Code ran those calls without asking you. Now it approves a call only when one of your rules has `action: allow`, and Claude Code asks about the rest as it would without Veto. If you have the hook already, run `veto install claude-code --force` to replace it.
