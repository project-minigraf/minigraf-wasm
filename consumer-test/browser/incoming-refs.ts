// Compiled against the installed tarball, never a source-tree declaration.
import { BrowserDb, type IncomingRefs } from '@minigraf/browser'

const tx = BrowserDb.openInMemory().beginWrite()
const result = tx.incomingRefs('3d0665da-b9c8-51cf-89e6-bef40ac4981c', 10, 100)
const typed: IncomingRefs = result
const records: number = typed.recordsExamined

if (result.status === 'complete') {
  const links: Array<{ source: string; attribute: string }> = result.links
  links.forEach(({ source, attribute }) => console.log(source, attribute, records))
  // @ts-expect-error Complete results have no exhausted budget.
  result.budget
} else {
  const budget: 'links' | 'records' = result.budget
  console.log(budget, records)
  // @ts-expect-error Exhaustion never exposes partial links.
  result.links
}

// @ts-expect-error Both budgets are mandatory.
tx.incomingRefs('3d0665da-b9c8-51cf-89e6-bef40ac4981c', 10)
// @ts-expect-error The target is a UUID string.
tx.incomingRefs(123, 10, 100)
// @ts-expect-error Budgets are numbers, not bigint.
tx.incomingRefs('3d0665da-b9c8-51cf-89e6-bef40ac4981c', 10n, 100)
