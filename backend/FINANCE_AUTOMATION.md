# Local service finance automation

Use a trusted backend terminal with your Django virtual environment active.
Keep the existing web server running separately. No new schema or package is required.

## Local QA

Run from the directory containing manage.py. The examples assume the Riyadh test
region (1), employee M3, and the December 2026 QA dataset.

    python manage.py check
    python manage.py makemigrations finance --check --dry-run
    python manage.py test finance --verbosity 2
    python manage.py reconcile_service_finance --manager M3 --region 1 --since 2026-12-01 --job 1

Without --apply, the command previews eligible postings without saving entries or alerts.
PREVIEW shows proposed amounts. KEEP means a matching allocation exists.
REVIEW explains which work requires attention. A run can record one item and
leave another item on the same job for review. Check the printed references.
The preview uses current data. Applying checks the sources again.

To record only the reviewed Job 1 candidates, repeat that command with --apply.
Run it again to verify that matching entries are kept. Look in Financial management,
Profit & loss, Riyadh, Job profitability and Activity. See Finance alerts for
exceptions. Follow up on old alerts manually after correcting their source.
Use Reverse entry with a new reference for an erroneous posting in an open period.
Correct it manually after reversal. The worker does not recreate reversed entries.

## Continuous local testing

    python manage.py reconcile_service_finance --manager M3 --region 1 --since 2026-12-29 --apply --watch

This checks the selected region every 60 seconds while the terminal is open.
Stop it with Ctrl+C. It does not install a Windows service. Without --job, it
processes all eligible jobs within scope. Preview the same scope before enabling it.
Use one worker per region. The start date includes work and invoices on that date.
Earlier documents and invoices need manual review. This is a trusted operator
command, not an interactive login. Only use an authorizing manager's employee ID.
The script rechecks the role and region each cycle. Ledger entries identify the
manager, automatic source, and underlying record IDs. Do not expose the command
to untrusted users. No actual money is moved.

## Rules

* Ordinary service jobs only. Completed equipment needs an approved original
  completion card. Inspection-only service requires a completed inspection visit,
  approved original customer inspection, no approved repair quotation and only
  service lines. Revisions require manual reconciliation.
* Each issued invoice must refer to one machine on every line. Recognition uses
  the later of work date and invoice date, with the existing tax and credit cap.
  Partial allocations, ambiguous tax credits, mixed equipment, AMC and rental terms
  stay manual. Existing credit and void logic remains in the live statement.
  Credits and voids do not rewrite saved snapshots or original entries.
* For parts, enter the real supplier purchase linked to the approved quote line.
  The approved card must contain a linked work item with actual quantity used.
  A single purchase batch, enough stock and no conflicting consumption are required.
  Costs use the existing purchase and freight formula. Review unlinked expenses
  separately since the software cannot infer whether two unrelated documents
  represent the same purchase.
* Labour remains manual unless --hours is supplied. Use the confirmed monthly
  hours denominator applicable to all selected employees and months.
  Do not enable for mixed working schedules. Use confirmed payroll and actual
  completed visit times. Payroll cost times visit seconds divided by monthly
  seconds is reclassified from operating to direct costs. Existing manual
  allocations, overlaps, cross-month visits and missing data need review.
* Sales, invoice issuance, payments, payroll confirmation, actual supplier prices,
  expense approvals, reimbursements, recurring costs, period closing and all
  exceptions remain under staff control. The worker does not create cash receipts.
* Review existing entries if staff edit source documents after posting. This
  worker never deletes posted amounts or auto-reverses later source changes.
  The job table shows selected-period cash receipts alongside revenue. Gross
  profit excludes general overhead. Incomplete costs can overstate profit.
