# Finance batch 1 — local development only

Reference backend commit: 1c4baddbb6243a99e41af1a33e743640bea3654b.
This is the first independently testable slice of the requested financial system.
It is not a complete P&L or statutory accounting system.

## What this batch does

- Adds a separate finance Django app and staff-only pages under /admin/finance/.
  The customer React app and its APIs are unchanged.
- Authorizes Manager overview and approvals using an active staff account,
  employee profile, Manager group (not also Technician) and existing global/
  regional scope. Admin, Sales and other groups do not inherit Manager access.
- Technician accounts with a regional employee profile may submit their own
  expenses. Other regional staff may be granted the explicit
  finance.submit_staff_expense permission by an authorized administrator.
  Managers are not given that permission automatically. Employees cannot pick
  another employee, region or currency; job links are restricted to assigned
  accepted/completed jobs within their own region. The vehicle number is a
  recorded text value for now, not a fleet record.
- Accepts JPEG/PNG/WebP actual image receipts up to 8 MB, previews the selected
  image, stores private evidence, and allows scoped preview/download only.
  Missing receipt requires an explanation and explicit Manager approval reason.
  Exact receipt-image duplicates are blocked across claims; the same amount alone
  is not a duplicate. Previous receipt versions and expense snapshots are kept.
- Supports Pending approval, Correction requested, Approved, Rejected and
  Cancelled. Employees can correct and resubmit returned claims or cancel
  unreviewed claims. No silent edit/delete of approved records. A Manager cannot
  approve their own claim. Approval history remains separate from reimbursement.
- Approved personally paid claims can be reimbursed in parts. Reimbursement is
  a record of actual payment, not another expense or a money transfer.
- Shows current issued billing, tax, posted collections and issued credits
  for selected inclusive regional-local dates; current receivables, overdue
  balances and published uninvoiced charges are all-date snapshots. Approved
  and unapproved employee expenses are reported separately by currency.
  This is live operational data, not a closed-period historical ledger.
  There is deliberately no calculated gross/net profit yet.

## Migration and safety

New migration finance.0001_initial creates four new tables (Expense, Receipt,
ExpenseEvent, Reimbursement), constraints and an explicit submit permission.
It does not change or backfill existing web tables. It depends on
web.0019_rental_returns. Do not reset or flush the database. Check the actual
working branch and migrations before applying. To remove the app before any
financial data is entered, review a reverse migration plan first. After entry,
preserve the data and use a reviewed forward correction, not a destructive rollback.

The isolated verification harness used Django 6.1.2, the reference project's
actual model definitions and an equivalent fresh web schema, SQLite and synthetic
records. Eleven finance tests passed; the finance migration has no detected
model drift in that harness. These are not tests of the complete existing
project, its historic migration chain, actual private object storage or
PostgreSQL concurrency. Run the included tests and all existing regression tests
on the real development project before considering a merge. Finance actions
use transactions and row locking; PostgreSQL concurrency requires a dedicated
follow-up test. The staff bell is unchanged (pending approvals are shown on
the finance dashboard and claim statuses in My expenses).

## Manual first pass

1. Login as the Riyadh technician. Visit /admin/finance/my-expenses/new/.
   Enter Fuel, SAR 150, today's actual date, DEMO VEHICLE — FUEL EXPENSE,
   vehicle DEMO-ABC-1234, Paid personally, Cash, unique reference DEMO-FUEL-1,
   and upload a synthetic receipt image. Submit. Verify Pending approval.
2. Login as the Riyadh Manager. Visit /admin/finance/approvals/. Review claim
   and preview receipt; approve. If no receipt is present, review its reason
   and enter an approval explanation. Check the current-month overview:
   approved employee expense should increase SAR 150.
3. Record a SAR 100 actual reimbursement, then SAR 50, with distinct references.
   Status should change Partially reimbursed to Reimbursed. Approved expense
   total remains SAR 150. Test a separate correction/rejection claim and
   confirm Jeddah Manager and a different technician cannot see the Riyadh
   claim or its receipt via a direct URL. Admin without Manager group must
   receive 403 for the finance dashboard.

## Subsequent batches

Vehicle registry with approval and assignment history, configurable categories,
multiple receipts/PDF evidence, manager-entered company expenses, staff inbox
integration, payroll and actual purchase/consumption records are still required.
Then add recognized revenue policies, direct-cost allocations, AMC/rental
billing and profitability, finalized period reconciliation, Manager-only PDF/
Excel reports and financial safeguards. Confirm recognition, tax treatment,
currency and allocation policy with the company finance owner before relying
on profit numbers. Never use a missing actual cost as zero, an invoice plus
payment as two revenues, or a reimbursement as another expense.
