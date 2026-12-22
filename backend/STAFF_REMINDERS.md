# Scheduled staff reminders

Apply migrations and run the command from the directory containing manage.py.
Use the same database, environment and Python interpreter as the web service.

    python manage.py process_staff_reminders --dry-run
    python manage.py process_staff_reminders

Schedule the second command every five minutes with one scheduler. For example,
use `*/5 * * * *` in a cron service with the same environment as the backend.
Run the command once per invocation. It does not process customer email.
The first live run includes existing open work that has already passed a threshold.
Preview counts apply to the time of the preview. Repeated runs reuse notification
keys for each recipient. Old inbox messages remain available.

## Configuration

Defaults apply without configuration. Override selected keys with a JSON object
in the STAFF_REMINDER_INTERVALS environment variable. For example, in .env use

    STAFF_REMINDER_INTERVALS='{"digest_hour":8,"assignment_hours":12,"escalation_hours":24}'

| Key | Default | Meaning |
| --- | --- | --- |
| contract_days | [30,15,7] | Days before the contract ends. The final day also triggers a notice. |
| maintenance_days | [7,1] | Local calendar days before the manually entered service date |
| digest_hour | 0 | First eligible hour for the daily regional summary, from 0 through 23 |
| assignment_hours | 12 | Time after dispatch before reminding the technician |
| escalation_hours | 24 | Time after dispatch before alerting the dispatcher |
| appointment_hours | 24 | Lead time before scheduled start |
| overdue_grace_minutes | 0 | Additional time after scheduled end before the overdue alert |
| reschedule_hours | 24 | Staff response time after a request or customer acceptance of an alternative |

Date reminders use the region's time zone. A missed calendar day is not replayed.
The contract end date is inclusive. Sales receives expiry information with a
customer link. Manager and Admin receive the contract link. The dispatcher
receives the escalation. For overdue visits the responsible manager is the
dispatcher or, without a linked assignment, the appointment creator. These
recipients need an active in-scope Manager or Admin account. Overdue visits
require a planned or confirmed appointment with no actual arrival or end.

## AMC assignment list

Set Next service due date on each active coverage. Update it manually after service.
The daily summary lists unassigned, overdue equipment with active coverage and
contract. Open View overdue maintenance for the current list. The list reflects
changes since the notification was created. Use Create maintenance job to review
the equipment, then confirm to create one open AMC job and open dispatch.
Existing matching work offers Assign technician or Reassign technician.

For existing records, link the Job Equipment to the coverage and use the original
due date as the AMC job's requested date or the maintenance appointment's original
due date. A rescheduled visit keeps its original due date. Review older records
without either link before creating jobs. A repair/maintenance assignment in
pending or accepted state removes that cycle from the list. Declining restores
it. A completed cycle stays off the list. Inspection assignments do not count.

## Commercial and operational alerts

Apply web migration 0017. It updates notification choices only. Preview with
`python manage.py process_staff_reminders --dry-run` before enabling the schedule.
These are staff inbox messages. They do not send customer delay notices,
issue invoices, change work status or retry an email.

| Event | Recipients | First eligible run |
| --- | --- | --- |
| Sent quotation awaiting a decision | Manager and Sales Executive | Within 48 hours before expiry |
| Quotation expired without a decision | Manager and Admin | From expiry until seven days after expiry (exclusive) |
| Issued invoice with a positive balance | Manager and Admin | After the due date in the invoice region |
| Completed job needing billing review | Manager and Admin | All remaining equipment complete, no draft or issued invoice |
| Open work past estimated completion | Manager and Admin | After the recorded estimate |
| Customer email failed | Admin | Fifth unsuccessful attempt in either outbound queue |
| Document generation failed | Admin | During publication, or on discovery of a stored failed document |

In STAFF_REMINDER_INTERVALS, quotation_hours defaults to 48 and
expiry_catchup_hours to 168. Both accept positive integer hours up to 8760.
The expiry window allows for scheduler downtime. The first run can include
older unpaid invoices, completed work and exhausted delivery attempts.

Billing review includes AMC work only when there is a published outstanding
charge. For other jobs with charge records the same rule applies. A non-AMC
job without charge records is flagged for review. No invoice is created
automatically. Payment amounts are snapshots after posted payments and credits.
Record links and actions require current permissions and scope.

Each role includes eligible global employees. Technicians are excluded.
Reminders are once per recipient and deadline, billing review once per job,
and stored failure alerts once per queue or document record. PDF exceptions
are grouped by source, kind and UTC day. A failed approval rolls back before
its alert is written. Original errors still propagate to the caller.

Run process_portal separately for customer delivery. Pending and cancelled
messages do not trigger failure alerts. process_staff_reminders can recover
exhausted attempts and stored failed documents without sending email.
