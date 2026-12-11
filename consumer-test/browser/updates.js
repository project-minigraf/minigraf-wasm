import { expectCode } from './incoming-refs.js'

const UPDATE = `(update [:where [?e :task/status :draft]
  :retract [[?e :task/status :draft]] :assert [[?e $attribute $status]]
  :max-work $work :max-writes $writes])`
const bindings = {
  attribute: { type: 'keyword', value: ':task/status' },
  status: { type: 'keyword', value: ':ready' },
  work: 1000,
  writes: 6,
}
const STATUS = '(query [:find ?s :where [?e :task/status ?s]])'
const rows = (json) => JSON.stringify(JSON.parse(json).results.sort())
const READY = '[[":ready"],[":ready"],[":ready"]]'
const DRAFT = '[[":draft"],[":draft"],[":draft"]]'
const LITERAL = '(update [:where [?e :task/status :ready] :assert [[?e :seen true]] :max-work 1000 :max-writes 3])'

export async function writeUpdates(db, check) {
  const tx = db.beginWrite()
  tx.execute('(transact [[:a :task/status :draft] [:b :task/status :draft] [:c :task/status :draft]])')
  for (const [change, code] of [
    [{ work: 1 }, 'QRY-016'],
    [{ writes: 1 }, 'QRY-017'],
    [{ attribute: ':task/status' }, 'API-024'],
    [{ work: -1 }, 'PRS-115'],
  ]) {
    expectCode(() => tx.executeWith(UPDATE, { ...bindings, ...change }), code, check, 'rejected update')
    check(rows(tx.execute(STATUS)) === DRAFT, `${code} leaves earlier staging unchanged`)
  }
  expectCode(() => tx.executeWith(UPDATE, {}), 'API-022', check, 'missing slots')
  expectCode(() => tx.executeWith('(transact [[:x :n 1]])'), 'API-029', check, 'typed command boundary')
  const result = tx.executeWith(UPDATE, bindings)
  check(result === '{"ok":true}', 'typed update retry succeeds')
  const ready = JSON.parse(tx.executeWith(
    '(query [:find ?s :where [?e :task/status ?s] [(= ?s $wanted)] [(keyword? ?s)]])',
    { wanted: { type: 'keyword', value: ':ready' } },
  )).results
  check(JSON.stringify(ready) === READY, 'typed query sees exactly three stored Keywords')
  check(tx.execute(LITERAL) === '{"ok":true}', 'literal update sees the typed update')
  check(rows(tx.executeWith('(query [:find ?v :where [?e :seen ?v]])', null)) === '[[true],[true],[true]]', 'literal update stages exactly three facts')
  const getter = {
    get unused() {
      expectCode(() => tx.executeWith('invalid', { invalid: Symbol() }), 'INT-001', check, 'getter reentry')
      return 1
    },
  }
  check(rows(tx.executeWith(STATUS, getter)) === READY, 'query survives binding getter reentry')
  await tx.commit()
  expectCode(() => tx.executeWith('invalid', { invalid: Symbol() }), 'API-018', check, 'finished before conversion')
  expectCode(() => tx.execute(LITERAL), 'API-018', check, 'finished literal update')
  tx.free()

  const rollback = db.beginWrite()
  rollback.executeWith('(update [:where [?e :task/status :ready] :retract [[?e :task/status :ready]] :max-work 1000 :max-writes 3])')
  check(rows(rollback.executeWith(STATUS)) === '[]', 'rollback transaction sees its update')
  rollback.rollback()
  rollback.free()
  readUpdates(db, check)
}

export function readUpdates(db, check) {
  const tx = db.beginWrite()
  check(rows(tx.executeWith(STATUS)) === READY, 'committed statuses persist; rollback leaves them unchanged')
  check(rows(tx.executeWith('(query [:find ?v :where [?e :seen ?v]])')) === '[[true],[true],[true]]', 'literal update persists')
  tx.rollback()
  tx.free()
}
