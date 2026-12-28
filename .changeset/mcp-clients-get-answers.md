---
"veto-bash": patch
---

`veto-bash mcp serve` now works with MCP clients. They send one message per line, but the server waited for a `Content-Length` header and never answered. `veto-bash mcp init` now prints a config that uses the rules in your project and needs no API key.
