# Security

## Report a problem

Please don't open a public issue. Write to [security@plaw.io](mailto:security@plaw.io), or [report it privately on GitHub](https://github.com/PlawIO/veto/security/advisories/new).

Tell us:

- what you found, and in which package and version,
- the steps to see it, with the rule and the call if there are any,
- what someone could do with it.

We reply within two business days. Once we've confirmed the problem, we aim to publish a fix within 14 days, and we name you in the release notes unless you'd rather not.

Please give us time to fix it before you write about it. We'll agree on a date with you.

## What we want to hear about

- A way for an agent to run a call that a rule should stop.
- A way for private details to get past a rule that hides them.
- A rule that Veto can't read and ignores, instead of refusing the call.
- A weak spot in one of our packages, or in a package they depend on.
- A weak spot in veto.so or its API.

## What we don't fix here

- What an AI model itself does or says. Its provider handles that.
- A rule that does what it says but misses another way to do the same thing. Every rule only catches what it describes. If one of our own policy packs has such a gap, do tell us.
- Slowing down a copy of Veto that you run yourself, unless someone else could do it to you.

## Versions

Only the latest version of each package gets fixes: `veto-sdk`, `veto-cli`, `create-veto-app`, `veto-bash` and `veto-receipt-protocol` on npm, and `veto` on PyPI.
