# Finance workspace • local QA

Apply once over Batch 1 on backend 1c4badd. Leave the customer application unchanged.
Use your activated PowerShell environment in the folder containing manage.py.
Stop the development server before applying. Keep the original patch and your working changes.
Do not reset or clean the checkout. If Batch 1 is uncommitted, inspect git status and
commit only the reviewed Batch 1 files before applying the new patch.

## Check, then install

1. Check the intended branch and patch. Stop on any failed command.

    $repo = git rev-parse --show-toplevel
    $patch = "$env:USERPROFILE\Downloads\al-ethijahath-finance-controls.patch"
    git branch --show-current
    git status --short
    git -C $repo apply --check $patch

2. Apply once. Install the Excel writer and PDF reader in your venv.

    git -C $repo apply $patch
    python -m pip install -r .\finance-requirements.txt
    python -m pip check

3. Verify before migrating your local data.

    python manage.py check
    python manage.py makemigrations finance --check --dry-run
    python manage.py showmigrations finance
    python manage.py migrate finance --plan
    python manage.py test finance --verbosity 2

Expect 0001 checked, finance migrations 0002 through 0004 pending and no ungenerated changes.
On PostgreSQL check that the simultaneous invoice allocation test ran.
Tests use Django's disposable test database. Never point TEST.NAME at your working database.
If any check fails, stop and capture the output.

## Local migration

Back up the local database and private media before applying migrations. Verify the backup.
Apply only after checking the plan above.

    python manage.py migrate finance
    python manage.py showmigrations finance
    python manage.py runserver

Vehicle and VehicleHistory record approvals and assignments. Category adds regional
subcategories. Entry holds confirmed postings, their evidence, sources, allocation
details and author. ReviewSnapshot stores fixed copies of past monthly reports.
Expense adds optional vehicle and maintenance fields. The current-receipt limit
is removed to allow sets. Corrections replace a set while preserving old evidence.
There is no automatic cost, payroll or vehicle backfill. Existing text plates remain.
Keep private storage private. No staff file should be served through a public media URL.

## New-feature tests only

Use a local test database. Record totals before each change and compare the difference.
Use unique DEMO references. Work with the current month and Riyadh in SAR.

### Round 1 • Vehicles

1. T1 opens http://127.0.0.1:8000/admin/finance/vehicles/ and submits DEMO-RYD-28,
   Toyota Hilux diesel, Personal. Expect Pending.
2. M3 opens http://127.0.0.1:8000/admin/finance/workspace/ → Riyadh → Vehicles.
   Review or reassign. Keep T1 and set Active. Verify the history.
3. T1 opens http://127.0.0.1:8000/admin/finance/my-expenses/new/ and selects
   the plate. T2 should have no access to T1's assigned plate or receipts.

### Round 2 • Claims

1. M3 adds subcategory Engine oil in the workspace. T1 submits DEMO-OIL,
   Vehicle maintenance, 120, odometer 35000, company funds. Attach two different
   test receipts, one PDF and one image.
2. M3 opens Expense notifications, reviews the attachments and approves.
   Vehicle costs and operating costs both show the same 120. Net falls by 120 once.
3. Check T1's expense notifications. A new claim with the same file must fail.
   A reimbursement on a separate personal claim must leave net unchanged.

### Round 3 • Materials

1. M3 opens Record costs, payroll or revenue → Supplier purchase. Use DEMO-HOSE,
   3 units at 100, freight 6, supplier DEMO Parts. Attach proof or explain the exception.
   Leave quotation line blank for this stock example. Net stays unchanged.
2. Consume materials → DEMO-USE, source DEMO-HOSE, 2 units, machine 3A.
   Direct costs rise by 204. One unit remains.
3. Try another 2 units. Expect rejection. Review the machine and Job 3 groups.
   These groups are alternate views of the same 204.

### Round 4 • Salary

1. M3 records DEMO-PAY for T1 on the first of an unused month. Basic 1000,
   employer 50, deductions 100. Expense 1050. Net pay 900. Duplicate month blocked.
2. Allocate salary → DEMO-LAB, source DEMO-PAY, 300 to 3A within that month.
   Salary overhead becomes 750. Direct labour becomes 300. Total stays 1050.
3. Salary payment → DEMO-SENT, 900. Expect zero remaining. Another payment is blocked.
   Copy for review prepares a new record only. Always change date and reference.

### Round 5 • Allocation and profitability

1. M3 selects an issued test invoice. For the original RYD-INV-000001 with
   total 890, tax 0 and credit 99, the maximum before other allocations is 791.
   If unchanged, recognize 100 against 1A with DEMO-SALE. An additional 692 must fail.
   Payments and the separate pending charge never create recognized income.
2. Record AMC or rental terms for a matching test agreement. Expect no earned income.
   Review quantities after partial returns. Use a matching issued invoice and only the
   agreed earned portion. An invoice from a different customer must fail.
3. Add a direct cost of 150 to an agreement with 100 recognized and no other
   activity. Expect a 50 loss. A direct entry requires a supplier and target.

### Round 6 • Audit and reports

1. Record overhead DEMO-RENT of 200 for a past month. Select that full month,
   save a snapshot with a review note and open both PDF and Excel.
2. Reverse DEMO-RENT with a new reference and reason. Check that the live
   period changes and the stored snapshot does not. No reversal of payroll here.
3. M2 opens the same Riyadh report, evidence and snapshot URLs. Expect denial.
   T1 and A1 cannot open Manager reports. M1 can choose each region separately.

## Interpretation and limits

This is a provisional internal report. Managers enter period allocations using issued
invoices, with one unique reference per allocation. The form caps total allocations
but cannot verify the commercial purpose of two distinct references. Verify the
invoice actually covers each rental or agreement. There is no automatic rental bill.
Record terms manually. Current rental counts come from the operational records.
Use the current region currency. Reconcile old currency records separately.
Full credits reduce the invoice ceiling because credit tax components are unavailable.
Later credits, voids and reversals can restate earlier live figures. Review affected
periods. Archived snapshots are fixed review copies, not accounting locks.
Use full months to review payroll. Labour is charged on its allocation date and
removed from salary overhead on the first of the month. Partial date ranges can
therefore show only one side. Unassigned global employees need a regional allocation
policy. Missing payroll checks use today's regional roster. Figures remain provisional.
Job-related claims are direct. Use separate inputs only for independent amounts.
Expense activity and Finance alerts are separate. The latter includes automatic claim updates and scheduled review messages. PDF evidence downloads as a file. Check local handling of non-Latin
text in generated reports. Keep Excel exports private.

## Recovery and version control

Before migration, git apply --check -R followed by git apply -R on this patch
can undo unchanged code. After migration avoid reversing 0002 against populated
data. That would drop new records and can fail where multiple receipts are current.
Restore a verified matching database, media and code backup on a separate copy
or use a forward correction. Do not flush the working database.
After QA inspect git status, stage only the reviewed finance sources, requirements
and this guide, inspect git diff --cached, and commit on your own branch.
Push only when authorized, to your own remote branch.

## Monthly controls and alerts

Migration 0003 stores period events, salary correction versions, schedules, monthly
proposals and recipient-specific alerts. Migration 0004 stores regional alert limits.
Neither creates fictitious transactions. Only Managers within scope can manage these.
M1 is the global Manager. M3 works in Riyadh. M2 should have no Riyadh access.

### Round 7 • Recurring proposals and corrections

1. M3 opens the regional workspace. Find a previous month's salary or overhead
   in Latest entries. Click Repeat monthly. A past template starts this month.
   A current template starts next month. Open Monthly controls. Nothing is posted yet.
2. Review the proposal. Check its amount and save once. Refresh. The proposal
   disappears. Skip ignores one proposal. Stop ends that schedule and discards its
   unposted proposals. Use a newer entry as a new template if needed.
3. Select Correct salary on the posted salary. Enter a reason and change the basic
   amount. Check Salary corrections for old and new values. Try reducing below
   payments or allocated labour. Confirm rejection. Payment records never move.

### Round 8 • Comparison, alerts and closing

1. Open Compare periods and filter activity. Use a customer, job, machine, employee,
   rental, vehicle or contract with activity. Verify the prior period is the same
   number of days immediately before the selected dates. Check both exports.
2. Set a test claim limit of 100 and vehicle limit of 110 in Monthly controls.
   Run python manage.py process_finance_reminders twice. For an approved vehicle
   claim of 150 this month, expect one alert per threshold per Manager.
   T1 should see only personal expense updates. Zero disables a threshold.
3. Review a full past month. Resolve pending expenses and proposals. Explain any
   outstanding review warnings. Close the month in Monthly controls. Try adding
   an expense dated in that month. It should fail. Reopen as M1 with a reason.
   Close again and verify both archive versions remain available.

Closing covers finance postings and claim approvals. It does not stop operational
invoicing, credits, voids or customer payments. Use Closed report for the frozen
numbers and the live workspace for current operational values. A saved review
snapshot never closes a month. Warnings require human review. Claims and proposals
awaiting action block closure. The roster may include employees without a salary.

### Daily automation on Windows

The following PowerShell commands are optional on a test PC. Use a single scheduler
on the deployed server. The task runs with the signed-in Windows account. It needs
the project folder, venv and local database available. Use a unique task name.

    $python = (Get-Command python).Source
    $folder = (Get-Location).Path
    $action = New-ScheduledTaskAction -Execute $python -Argument 'manage.py process_finance_reminders' -WorkingDirectory $folder
    $trigger = New-ScheduledTaskTrigger -Daily -At '09:00'
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable
    Register-ScheduledTask -TaskName 'AlEthijahathFinanceLocal' -Action $action -Trigger $trigger -Settings $settings

To remove the test schedule run
Unregister-ScheduledTask -TaskName 'AlEthijahathFinanceLocal'

Finance alerts stay in the finance area. Claim status messages appear immediately.
The daily command checks current-month warnings, overdue reviews, high spending,
upcoming schedules and due proposals. Opening Monthly controls also prepares
due proposals. No scheduled task is installed by the patch itself.
