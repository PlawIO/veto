# veto-receipt-protocol

Writes and checks decision receipts for [Veto](https://github.com/PlawIO/veto). A receipt is the record of one tool call that Veto decided about: the tool, the rule and the answer.

Each receipt holds the hash of the one before it, so `verifyDecisionReceiptChain()` finds one that was changed, removed or moved. It can't see what happened to the last receipt, because nothing comes after it. If you need to prove that nothing is missing at the end, keep the last hash somewhere else.

[This example](https://github.com/PlawIO/veto/tree/master/examples/neon-postgres) writes receipts, stores them in a database and checks them again.

You don't need this package to use Veto. Start with [`veto-sdk`](https://www.npmjs.com/package/veto-sdk).

## License

[Apache 2.0](https://github.com/PlawIO/veto/blob/master/LICENSE). Veto is made by [Plaw](https://plaw.io).
