# AMC eligibility for new work (Category C3)

No database schema change. One parent service job still belongs to one
company and site; its machines may use different AMC contracts. The actual
contract is determined by each JobEquipment.amc_coverage reference.

- In Add service job, choose Job type first. AMC companies and sites must
  have eligible covered equipment on the requested date (today if blank
  or overdue). Ordinary Service and General jobs keep their existing
  company/site choices. The requested date is not a scheduled visit.
- In Add job equipment, equipment must belong to the job's company and
  current site and must not be retired. AMC jobs require active coverage
  and an active contract, both within their dates. A sole eligible
  coverage is selected automatically; multiple choices require staff
  selection. The parent job does not select a contract.
- Validate new AMC assignments, appointments and accepted reschedules,
  including both local calendar dates for an overnight visit. Eligibility
  is checked again before new arrival; departures remain available.
- Customer requests remain ordinary service requests regardless of AMC
  coverage. Customers can propose a reschedule; staff must offer/confirm
  an eligible date or reject the request. Existing attendance/history
  remains intact. Unchanged historical references can still be viewed.
- The AMC coverage admin list shows company, current site and current
  eligibility and supports search. No prior documents or data are changed.
- Next service due dates and scheduling stay manual; the existing staff
  reminder shortcut still creates a job, not an automatic appointment.
  Manual completion cards, quotations and invoicing are unchanged.

Checks are applied in operational views and validated forms/models.
Direct database writes and bulk updates are not a new integrity boundary.
