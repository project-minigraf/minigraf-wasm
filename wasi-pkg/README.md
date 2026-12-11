# @minigraf/wasi

WASI WebAssembly package for Minigraf.

This package contains the `wasm32-wasip1` build of the Minigraf REPL as
`minigraf-wasi.wasm`, plus a small Node.js ESM loader. It is for server-side
WASM runtimes such as Wasmtime, Wasmer and Node's WASI support. The REPL reads
Datalog commands from stdin and prints the results to stdout, over an
in-memory database.

## Quick start

In `repl.mjs`:

```js
import { WASI } from "node:wasi";
import { startMinigrafWasi } from "@minigraf/wasi";

const wasi = new WASI({ version: "preview1", args: ["minigraf"], env: process.env });
await startMinigrafWasi(wasi);
```

```bash
printf '%s\n' '(transact [[:alice :name "Alice"]])' '(query [:find ?n :where [?e :name ?n]])' | node repl.mjs
```

## Transactions

This package runs the command-line REPL and has no library API. Each
successful command commits independently. If a command fails, earlier commits
are unchanged. The REPL has no begin, commit, or rollback commands. For
explicit write transactions, use a 3.x binding such as `@minigraf/browser`
(`BrowserDb.beginWrite()`) or the Node.js package `minigraf` (minigraf#824).

Bounded `update` is unavailable in the auto-commit REPL (`API-028`). A rejected
update leaves earlier transacted facts unchanged. Use Rust compiled for WASI
(`WriteTransaction::execute_with` or `OwnedWriteTransaction::execute_with`) or a
transaction-capable binding such as `@minigraf/browser` or Node.js `minigraf`.

The REPL has no incoming-reference lookup command. To look up incoming
references in a transaction, use the 3.x Rust `minigraf` crate built for WASI
(`WriteTransaction::incoming_refs` or `OwnedWriteTransaction::incoming_refs`)
or a 3.x binding such as `@minigraf/browser` (`tx.incomingRefs`) or `minigraf`
for Node.js.

Use `MINIGRAF_WASI_WASM_PATH` or the `wasmPath` option to point the loader at
an alternate `.wasm` file during tests or custom packaging.

## License

MIT OR Apache-2.0
