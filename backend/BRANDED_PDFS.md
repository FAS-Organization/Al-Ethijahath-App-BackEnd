# Branded PDFs

The backend defaults to the legacy renderer. For a staging preview set
`PDF_BRANDED_LAYOUT=True` in backend/.env or the process environment for
both Django and process_portal. Restart long-running processes after changes.
Set it to False to switch future renders back. No migration or frontend change.

Run from backend in your configured environment with a test database:

    python manage.py check
    python manage.py test web.test_pdf_templates
    python manage.py test web

Run the full suite with the flag off and on. Verify Pillow Arabic shaping
before enabling it for Arabic content:

    python -c "from PIL import features; assert features.check('raqm'), 'Install a Pillow build with libraqm'"

Include customer/pdf_templates/assets when packaging. Arabic lines are shaped
with Pillow and embedded as images, so those lines are not searchable text.
A missing logo falls back to the company name. Unavailable payment images
log a warning and point to Billing. The invoice payment QR comes from the
region and is not a regulatory tax QR.

Verify in staging with newly generated inspection, quotation, completion and
invoice files, an on-demand account statement and an unpublished AMC month.
Check real customer data, currency, tax, signatures and authorisation. Use
a test email backend when exercising the worker, which also sends queued mail.
Existing published documents and summaries are reused. Verified email-return
PDFs bypass rendering. Do not delete any records to force new output.
