// Consumer contract for @minigraf/browser, run by driver.mjs in two loads of
// contract.html: the first writes to an IndexedDB database, the driver reloads
// the page, and the second reads it back.
import init, { BrowserDb } from '@minigraf/browser'
import { writeIncomingRefs, readIncomingRefs, expectCode, complete, TARGET, statement } from './incoming-refs.js'
import { writeUpdates, readUpdates } from './updates.js'
import { checkVersions } from './versions.js'

const checks = []
const check = (ok, what) => {
  if (!ok) throw new Error(`failed: ${what}`)
  checks.push(what)
}

async function run() {
  await init()

  // Installed version, from the package the import map points at.
  const pkg = await (await fetch('/node_modules/@minigraf/browser/package.json')).json()
  const expected = new URL(location.href).searchParams.get('version')
  check(pkg.version === expected, `installed @minigraf/browser ${pkg.version}, expected ${expected}`)

  // In memory.
  const mem = BrowserDb.openInMemory()
  await mem.execute('(transact [[:alice :name "Alice"] [:alice :age 30]])')
  const rows = JSON.parse(await mem.execute('(query [:find ?n ?a :where [?e :name ?n] [?e :age ?a]])')).results
  check(JSON.stringify(rows) === '[["Alice",30]]', 'in-memory transact and query')

  // Prepared query (minigraf#181): parse once, run with plain and typed values.
  await mem.execute('(transact [[:bob :name "Bob"] [:bob :age 41]])')
  const pq = mem.prepare('(query [:find ?n :where [?e :age $age] [?e :name ?n]])')
  check(JSON.stringify(JSON.parse(pq.execute({ age: 30 })).results) === '[["Alice"]]', 'prepared query with a number')
  check(JSON.stringify(JSON.parse(pq.execute({ age: 41n })).results) === '[["Bob"]]', 'prepared query with a bigint')
  check(JSON.stringify(JSON.parse(pq.execute({ age: { type: 'integer', value: 30 } })).results) === '[["Alice"]]', 'prepared query with a typed value')
  let missing
  try {
    pq.execute({})
  } catch (e) {
    missing = e
  }
  check(typeof missing === 'string' && missing.startsWith('[API-022] '), `a missing slot is API-022 (${missing})`)

  // Limit setters (minigraf#872): each returns a new prepared query and
  // leaves the receiver unchanged.
  await mem.execute('(transact [[:n1 :next :n2] [:n2 :next :n3] [:n3 :next :n4]])')
  await mem.execute('(rule [(reach ?x ?y) [?x :next ?y]])')
  await mem.execute('(rule [(reach ?x ?y) [?x :next ?z] (reach ?z ?y)])')
  const reach = mem.prepare('(query [:find ?x ?y :where (reach ?x ?y)])')
  const limited = reach.withMaxIterations(1)
  let rounds
  try {
    limited.execute({})
  } catch (e) {
    rounds = e
  }
  check(typeof rounds === 'string' && rounds.startsWith('[INT-020] '), `withMaxIterations(1) limits the new query (${rounds})`)
  check(JSON.parse(reach.execute({})).results.length === 6, 'the receiver of withMaxIterations is unchanged')
  check(JSON.parse(limited.withMaxIterations(2 ** 32).execute({})).results.length === 6, 'a setter at usize::MAX or more is no limit')

  // Sets (minigraf#316): a set value comes back as an array, and binds as a
  // JS Set or the typed form.
  await mem.execute('(transact [[:alice :tags #{1 "x"}]])')
  const tags = JSON.parse(await mem.execute('(query [:find ?t :where [?e :tags ?t]])')).results
  check(JSON.stringify(tags) === '[[["x",1]]]', `a set value comes back as an array (${JSON.stringify(tags)})`)
  const member = mem.prepare('(query [:find ?n :where [?e :tags ?t] [(in? 1 $s)] [?e :name ?n]])')
  check(JSON.stringify(JSON.parse(member.execute({ s: new Set([1, 2]) })).results) === '[["Alice"]]', 'a JS Set binds')
  check(JSON.stringify(JSON.parse(member.execute({ s: { type: 'set', value: [3] } })).results) === '[]', 'a typed set binds')

  // User functions (minigraf#180): each value arrives as { type, value }, an
  // integer's value a bigint; a function that throws fails the query, QRY-014.
  await mem.execute('(transact [[:carol :name "Carol"] [:carol :age 12]])')
  mem.registerPredicate('adult?', (v) => v.type === 'integer' && v.value >= 18n)
  const adults = JSON.parse(await mem.execute('(query [:find ?n :where [?e :age ?a] [(adult? ?a)] [?e :name ?n]])')).results
  check(JSON.stringify(adults.map((r) => r[0]).sort()) === '["Alice","Bob"]', `a registered predicate (${JSON.stringify(adults)})`)
  mem.registerAggregate('product', {
    init: () => 1n,
    step: (acc, v) => acc * v.value,
    finish: (acc, count) => (count === 3 ? acc : -1n),
  })
  const product = JSON.parse(await mem.execute('(query [:find (product ?a) :where [?e :age ?a]])')).results
  check(JSON.stringify(product) === '[[14760]]', `a registered aggregate (${JSON.stringify(product)})`)
  mem.registerPredicate('boom?', () => {
    throw new Error('boom')
  })
  let thrown
  try {
    await mem.execute('(query [:find ?n :where [?e :age ?a] [(boom? ?a)] [?e :name ?n]])')
  } catch (e) {
    thrown = e
  }
  check(thrown === '[QRY-014] user function `boom?` failed: boom', `a function that throws is QRY-014 (${thrown})`)

  // Write transactions (minigraf#824): read-your-own-writes and a commit, a
  // rollback, and the database's calls refused with INT-001 while one is open.
  const txDb = BrowserDb.openInMemory()
  await txDb.execute('(transact [[:alice :name "Alice"]])')
  const nameQuery = '(query [:find ?n :where [?e :name ?n]])'
  const sortedNames = (json) => JSON.parse(json).results.map((r) => r[0]).sort()
  const tx = txDb.beginWrite()
  check(JSON.stringify(JSON.parse(tx.execute('(transact [[:bob :name "Bob"]])'))) === '{"ok":true}', 'a staged write returns ok')
  check(JSON.stringify(sortedNames(tx.execute(nameQuery))) === '["Alice","Bob"]', 'the transaction reads its own write')
  let guarded
  try {
    await txDb.execute(nameQuery)
  } catch (e) {
    guarded = e
  }
  check(typeof guarded === 'string' && guarded.startsWith('[INT-001] '), `execute while a transaction is open is INT-001 (${guarded})`)
  await tx.commit()
  check(JSON.stringify(sortedNames(await txDb.execute(nameQuery))) === '["Alice","Bob"]', 'the commit is visible')
  const rb = txDb.beginWrite()
  rb.execute('(transact [[:carol :name "Carol"]])')
  rb.rollback()
  check(JSON.stringify(sortedNames(await txDb.execute(nameQuery))) === '["Alice","Bob"]', 'the rollback discards')
  let finished
  try {
    rb.execute(nameQuery)
  } catch (e) {
    finished = e
  }
  check(typeof finished === 'string' && finished.startsWith('[API-018] '), `a finished transaction is API-018 (${finished})`)

  const versions = BrowserDb.openInMemory()
  await checkVersions(versions, check)
  const replaced = versions.query('(query [:find ?n :where [?e :version/n ?n]])')
  await versions.importGraph(versions.exportGraph())
  expectCode(() => replaced.snapshotVersion(), 'API-018', check, 'version after an import')
  const orphan = versions.query('(query [:find ?n :where [?e :version/n ?n]])')
  versions.close()
  expectCode(() => orphan.snapshotVersion(), 'API-018', check, 'version after the database closes')
  replaced.free()
  orphan.free()
  versions.free()

  // Test incoming reference lookup through the installed package (minigraf#925).
  const incoming = BrowserDb.openInMemory()
  await writeIncomingRefs(incoming, check)
  readIncomingRefs(incoming, check)
  const closed = incoming.beginWrite()
  incoming.close()
  expectCode(() => closed.incomingRefs(null, 'invalid', NaN), 'API-018', check, 'closed before argument validation')
  closed.rollback()
  closed.free()
  incoming.free()

  // Force an IndexedDB flush to fail. Restore the API before checking STG-046
  // so the test checks the database's failed state, not a second injected error.
  const failedName = `incoming-failed-${crypto.randomUUID()}`
  const failed = await BrowserDb.open(failedName)
  await failed.execute(statement('transact', ':incoming/a'))
  const transaction = IDBDatabase.prototype.transaction
  let injected = false, flushError
  try {
    IDBDatabase.prototype.transaction = function (stores, mode, ...options) {
      if (mode === 'readwrite') {
        injected = true
        throw new DOMException('consumer flush failure', 'InvalidStateError')
      }
      return transaction.call(this, stores, mode, ...options)
    }
    try { await failed.execute(statement('transact', ':incoming/b')) } catch (e) { flushError = e }
  } finally { IDBDatabase.prototype.transaction = transaction }
  check(injected && typeof flushError === 'string' && flushError.startsWith('[STG-048]'), `IndexedDB flush failed (${flushError})`)
  const readable = failed.beginWrite()
  complete(readable.incomingRefs(TARGET, 2, 100), [':incoming/a', ':incoming/b'], 100, check, 'incomingRefs after failed IndexedDB flush')
  let refused
  try { await readable.commit() } catch (e) { refused = e }
  check(typeof refused === 'string' && refused.startsWith('[STG-046]'), `failed-flush state still refuses commit (${refused})`)
  readable.free()
  failed.close()
  failed.free()
  const recovered = await BrowserDb.open(failedName)
  const persisted = recovered.beginWrite()
  complete(persisted.incomingRefs(TARGET, 1, 100), [':incoming/a'], 100, check, 'failed flush did not persist the second link')
  persisted.rollback()
  persisted.free()
  recovered.close()
  recovered.free()

  // Error type: a rejected promise whose reason starts with the error code,
  // as on every other API ("[PRS-011] Unknown command: nosuchcommand").
  let reason
  try {
    await mem.execute('(nosuchcommand [])')
  } catch (e) {
    reason = e
  }
  check(typeof reason === 'string' && /^\[PRS-011\] .*nosuchcommand/.test(reason), `the error carries its code (${reason})`)

  // IndexedDB-backed: survives a page reload.
  const db = await BrowserDb.open('contract')
  const query = '(query [:find ?n :where [?e :name ?n]])'
  if (sessionStorage.getItem('written') === null) {
    await db.execute('(transact [[:bob :name "Bob"]])')
    await writeIncomingRefs(db, check)
    await writeUpdates(db, check)
    db.close()
    sessionStorage.setItem('written', '1')
    return { phase: 'written', checks }
  }
  const names = JSON.parse(await db.execute(query)).results
  check(JSON.stringify(names) === '[["Bob"]]', 'IndexedDB database survives a page reload')
  readIncomingRefs(db, check)
  readUpdates(db, check)
  await checkVersions(db, check)
  db.close()
  return { phase: 'read', checks }
}

window.__result = await run().catch((e) => ({ error: String(e?.stack ?? e), checks }))
