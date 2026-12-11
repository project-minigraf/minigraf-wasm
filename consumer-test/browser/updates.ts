import { BrowserDb } from '@minigraf/browser'

const tx = BrowserDb.openInMemory().beginWrite()
const update: string = tx.executeWith(
  '(update [:where [?e :task/status :draft] :retract [[?e :task/status :draft]] :assert [[?e $attribute $status]] :max-work $work :max-writes $writes])',
  { attribute: { type: 'keyword', value: ':task/status' }, status: { type: 'keyword', value: ':ready' }, work: 1000, writes: 6 },
)
const query: string = tx.executeWith('(query [:find ?s :where [?e :task/status ?s]])')
const empty: string = tx.executeWith('(query [:find ?s :where [?e :task/status ?s]])', null)
// @ts-expect-error Bindings must be an object, null or undefined.
tx.executeWith('(query [:find ?s :where [?e :task/status ?s]])', 1)
void [update, query, empty]
