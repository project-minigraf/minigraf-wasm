import { expectCode } from './incoming-refs.js'

const NUMBERS = '(query [:find ?n :where [?e :version/n ?n]])'

// Leaves the database as it was, apart from the numbers it uses.
export async function checkVersions(db, check) {
  const before = db.query(NUMBERS)
  const start = before.snapshotVersion()
  check(typeof start === 'bigint', 'snapshotVersion is a bigint')

  const tx = db.beginWrite()
  tx.execute('(transact [[:version-a :version/n 1] [:version-b :version/n 2]])')
  const version = await tx.commitWithVersion()
  check(version === start + 1n, `commitWithVersion is the next number (${version} after ${start})`)
  const refused = tx.commitWithVersion()
  const finished = await refused.then(() => undefined, (e) => e)
  check(typeof finished === 'string' && finished.startsWith('[API-018]'), 'a finished commitWithVersion rejects')
  tx.free()

  check(before.nextBatch(1) === undefined && before.snapshotVersion() === start, 'an earlier cursor keeps its version at the end')
  const after = db.query(NUMBERS)
  const rows = JSON.parse(after.nextBatch(1))
  check(after.snapshotVersion() === version, 'a later cursor includes the commit')
  for (let batch; (batch = after.nextBatch(1)) !== undefined;) rows.push(...JSON.parse(batch))
  check(JSON.stringify(rows.sort()) === '[[1],[2]]', 'reading the version loses no rows')
  check(after.snapshotVersion() === version, 'the version is there after the last row')
  for (const cursor of [before, after]) {
    cursor.close()
    expectCode(() => cursor.snapshotVersion(), 'API-018', check, 'closed cursor version')
    cursor.free()
  }

  const nothing = db.beginWrite()
  nothing.execute(NUMBERS)
  check(await nothing.commitWithVersion() === undefined, 'no facts, no version')
  nothing.free()

  const undo = db.beginWrite()
  undo.execute('(retract [[:version-a :version/n 1] [:version-b :version/n 2]])')
  check(await undo.commitWithVersion() === version + 1n, 'a retraction has a version')
  undo.free()
}
