import { BrowserCursor, BrowserDb, BrowserWriteTransaction } from '@minigraf/browser'

type Same<A, B> = (<T>() => T extends A ? 1 : 2) extends (<T>() => T extends B ? 1 : 2) ? true : false

const read: Same<ReturnType<BrowserCursor['snapshotVersion']>, bigint> = true
const committed: Same<ReturnType<BrowserWriteTransaction['commitWithVersion']>, Promise<bigint | undefined>> = true

export async function includes(db: BrowserDb): Promise<boolean> {
  const version = await db.beginWrite().commitWithVersion()
  const snapshot = db.query('(query [:find ?n :where [?e :n ?n]])').snapshotVersion()
  const inferred: [Same<typeof version, bigint | undefined>, Same<typeof snapshot, bigint>] = [true, true]
  void inferred
  return version !== undefined && snapshot >= version
}
void [read, committed]
