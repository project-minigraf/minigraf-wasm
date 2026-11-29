// Shared by the main-thread contract and the OPFS module worker. The caller
// supplies a database from the installed package and the lane's check reporter.
// TARGET is the UUID of the :incoming-target entity, so that Keyword aliases
// exercise the same spelling as the actual Ref target.
export const TARGET = '3d0665da-b9c8-51cf-89e6-bef40ac4981c'
const SOURCE = 'abcdef02-2345-6789-abcd-ef0123456789'
const UNKNOWN = '00000000-0000-0000-0000-000000000000'
export const statement = (verb, attribute) => `(${verb} [[#uuid "${SOURCE}" ${attribute} #uuid "${TARGET}"]])`

export function expectCode(call, code, check, label) {
  let error
  try { call() } catch (e) { error = e }
  check(typeof error === 'string' && error.startsWith(`[${code}]`), `${label}: ${code} (${error})`)
}

export function complete(out, attributes, maxRecords, check, label) {
  check(Object.getPrototypeOf(out) === Object.prototype && out.status === 'complete', `${label}: complete plain object`)
  const actual = out.links.map(({ source, attribute }) => [source, attribute]).sort()
  const expected = attributes.map((attribute) => [SOURCE, attribute]).sort()
  check(JSON.stringify(actual) === JSON.stringify(expected), `${label}: exact links with canonical source UUIDs`)
  check(!('budget' in out), `${label}: no exhausted budget`)
  check(Number.isInteger(out.recordsExamined) && out.recordsExamined >= 0 && out.recordsExamined <= maxRecords,
    `${label}: records examined within budget`)
}

function exhausted(out, budget, maxRecords, check) {
  check(Object.getPrototypeOf(out) === Object.prototype && out.status === 'exhausted' && out.budget === budget,
    `incomingRefs exhausted(${budget}) plain object`)
  check(!('links' in out), `incomingRefs exhausted(${budget}) has no partial links`)
  check(Number.isInteger(out.recordsExamined) && out.recordsExamined >= 0 && out.recordsExamined <= maxRecords,
    `incomingRefs exhausted(${budget}) respects record budget`)
}

export async function writeIncomingRefs(db, check) {
  let tx, reenter, reentryResult
  db.registerPredicate('incoming-reenter?', () => {
    try {
      reentryResult = Promise.resolve(reenter()).then(() => 'unexpected success', (e) => e)
    } catch (e) { reentryResult = Promise.resolve(e) }
    return true
  })
  tx = db.beginWrite()
  try {
    tx.execute(`(transact [[:incoming-target :incoming/marker true]
      [#uuid "${SOURCE.toUpperCase()}" :incoming/a #uuid "${TARGET}"]
      [#uuid "${SOURCE}" :incoming/b #uuid "${TARGET}"]
      [:keyword :incoming/a :incoming-target]
      [:string :incoming/a "${TARGET}"]
      [:set :incoming/a #{#uuid "${TARGET}"}]])`)
    const marker = '(query [:find ?e :where [?e :incoming/marker true]])'
    check(JSON.parse(tx.execute(marker)).results[0][0] === TARGET, 'Keyword alias names the same incomingRefs target')
    complete(tx.incomingRefs(TARGET.toUpperCase(), 2, 100), [':incoming/a', ':incoming/b'], 100, check,
      'staged incomingRefs excludes Keyword, String and Set values')
    complete(tx.incomingRefs(UNKNOWN, 0, 0), [], 0, check, 'unknown incomingRefs with zero budgets')
    complete(tx.incomingRefs(UNKNOWN, -0, -0), [], 0, check, 'negative zero is a zero budget')
    exhausted(tx.incomingRefs(TARGET, 1, 100), 'links', 100, check)
    exhausted(tx.incomingRefs(TARGET, 2, 0), 'records', 0, check)
    exhausted(tx.incomingRefs(TARGET, 0, 0), 'records', 0, check)
    complete(tx.incomingRefs(TARGET, 2, 100), [':incoming/a', ':incoming/b'], 100, check, 'retry preserves earlier staged writes')
    complete(tx.incomingRefs(TARGET, 0xffffffff, 0xffffffff), [':incoming/a', ':incoming/b'], 0xffffffff, check,
      'largest browser budgets on a tiny dataset')

    for (const bad of [-1, 0.5, NaN, Infinity, -Infinity, 2 ** 32, Number.MAX_SAFE_INTEGER]) {
      expectCode(() => tx.incomingRefs(TARGET, bad, 100), 'API-017', check, `invalid maxLinks ${bad}`)
      expectCode(() => tx.incomingRefs(TARGET, 2, bad), 'API-017', check, `invalid maxRecords ${bad}`)
    }
    expectCode(() => tx.incomingRefs(TARGET), 'API-017', check, 'budgets are mandatory')
    expectCode(() => tx.incomingRefs('invalid', 2, 100), 'API-017', check, 'invalid UUID')
    expectCode(() => db.query(marker), 'INT-001', check, 'database is guarded during lookup transaction')

    for (const method of ['incomingRefs', 'execute', 'commit', 'rollback']) {
      reenter = () => method === 'incomingRefs' ? tx.incomingRefs(null, 'invalid', NaN)
        : method === 'execute' ? tx.execute('invalid') : tx[method]()
      reentryResult = undefined
      tx.execute('(query [:find ?e :where [?e :incoming/marker true] [(incoming-reenter? ?e)] :limit 1])')
      check(reentryResult !== undefined, `${method} reentry callback ran`)
      const error = await reentryResult
      check(typeof error === 'string' && error.startsWith('[INT-001]'), `${method} reentry is INT-001 (${error})`)
    }
    tx.execute('(transact [[:after-reentry :incoming/usable true]])')
    complete(tx.incomingRefs(TARGET, 2, 100), [':incoming/a', ':incoming/b'], 100, check, 'usable after invalid arguments and reentry')
    const committed = tx.commit()
    expectCode(() => tx.incomingRefs(null, 'invalid', NaN), 'API-018', check, 'finished before commit Promise settles')
    await committed
    expectCode(() => tx.incomingRefs(TARGET, 2, 100), 'API-018', check, 'finished after commit')
  } finally {
    tx.rollback()
    tx.free()
  }
}

export function readIncomingRefs(db, check) {
  const tx = db.beginWrite()
  try {
    complete(tx.incomingRefs(TARGET, 2, 100), [':incoming/a', ':incoming/b'], 100, check, 'committed incomingRefs')
    tx.execute(statement('retract', ':incoming/a'))
    tx.execute(statement('transact', ':incoming/rolled-back'))
    complete(tx.incomingRefs(TARGET, 2, 100), [':incoming/b', ':incoming/rolled-back'], 100, check,
      'staged retraction hides committed link')
    tx.rollback()
    expectCode(() => tx.incomingRefs(null, 'invalid', NaN), 'API-018', check, 'rollback finishes before argument validation')
  } finally {
    tx.rollback()
    tx.free()
  }
  const after = db.beginWrite()
  try {
    complete(after.incomingRefs(TARGET, 2, 100), [':incoming/a', ':incoming/b'], 100, check, 'rollback preserves committed links')
  } finally {
    after.rollback()
    after.free()
  }
}
