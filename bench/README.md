# Nightly binding benchmarks (Refs project-minigraf/minigraf#776 P16)

Run from this worktree after building the local binding. No released package
is loaded as a fallback. Build on Linux:

```sh
CARGO_TARGET_DIR="$PWD/target/p16" wasm-pack build --target web --out-dir pkg -- --features browser; npm install --no-save --package-lock=false playwright@1.55.0; npx playwright install chromium
node bench/nightly.mjs --test
```

With `--test`, the script runs each operation once and checks its expected
result without timing it. Omit it only in GitHub Actions to collect median latency (nanoseconds)
in `binding-results.json`. Do not run timed cases on a developer laptop or
on the occupied benchmark machine.

IDs use `binding/browser/` and the six suffixes
`prepared_execute/1k`, `cursor_batch_1/1k`, `cursor_batch_256/1k`,
`set_roundtrip/2`, `predicate/1k`, `aggregate/1k`.
Browser adds `indexeddb_write/1k` and `indexeddb_reopen/1k`.

Fixtures contain 1,000 deterministic integer facts and one two-element set.
Timing excludes setup, query preparation, function registration, and result
checks. It includes decoding results and closing cursors. Each call that takes
a set creates a new one. The callbacks run in JavaScript.

The [core binding benchmark guide](https://github.com/project-minigraf/minigraf/blob/main/docs/BINDING_BENCHMARKS.md)
lists which jobs run where, how each build verifies its core commit, the Bencher
testbeds, and exceptions that need a manual coverage decision. Each job allows a provisional
5–15 minutes, plus setup. The core `bindings` matrix uses a temporary Cargo
patch to build this binding against the commit it measures without changing
this repository's dependency.

In the original rollout, this binding PR had to merge before the core workflow
PRs. Phase B called for dispatching the core jobs one at a time, then checking
the uploaded results and benchmark history.
