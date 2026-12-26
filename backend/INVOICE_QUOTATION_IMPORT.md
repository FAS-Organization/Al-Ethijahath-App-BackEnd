# Import approved quotations into invoices (Category C2)

Create and save a draft invoice for a job. Use **Import approved quotation
lines** on the invoice change page or list. Choose any available full lines
from the job's current approved quotations (including multiple machines).
The invoice review shows the source, machine, quantities, prices and draft
totals. Alternatively add a single line via Invoice lines: select the invoice,
machine and available quotation line; the approved values fill automatically.

A linked line is reserved as soon as it is added to a draft. An issued invoice
continues to reserve it, including an invoice settled with credit notes.
Removing a linked draft line, discarding its draft, or validly voiding an
unpaid/uncredited invoice releases the source. Void records are preserved.
Use **Remove imported quotation lines** with the existing delete-line
permission, or delete the draft line from its change page. Approved quotation
values and source links cannot be modified on a linked invoice line.

The quotation stores its discount and tax at document level. Allocate each
over the complete ordered source-line list in proportion to original line
totals, rounding cumulative allocations to currency cents. These allocations
do not depend on which other lines are imported, so separate invoices for all
lines reconcile to the approved quotation exactly. For a zero-subtotal quote
with tax, the first source line receives the tax. Miscellaneous quotation
lines map to invoice category Other.

On issue, the server recomputes the totals and adds any separately entered
discount/tax for non-quotation charges. Approved allocations cannot be
overridden. The preview excludes additional manual discount/tax until issue.
If an invoice contains no linked quotation lines, the existing issue form
and calculations are unchanged. Neither completion status nor invoice
creation timing is newly restricted. Partial payments and pending charges
retain their existing workflows.

Protection is by existing invoice/source foreign keys, transactional
PostgreSQL row locking and model/issue validation (no schema migration).
Already-issued historical invoices are not rewritten. If an old draft
contains duplicate or inconsistent source links, correct it before issue;
the system rejects issuance instead of silently changing its amounts.
Raw SQL and bulk ORM operations bypass application validation and must not
be used for operational billing. Unlinked manual descriptions do not
prove whether a charge duplicates approved work; staff must review them.
