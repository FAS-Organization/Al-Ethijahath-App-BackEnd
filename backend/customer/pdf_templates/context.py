"""Project customer-facing values without passing model objects to the renderer."""
from zoneinfo import ZoneInfo


def publication_data(kind, source, job, machine, number, template, customer, address):
    zone = ZoneInfo(job.region.timezone)
    data = dict(
        number=number, customer=customer, address=address,
        reference=str(machine.reference if machine else job.pk),
        status=source.get_status_display(), version=getattr(source, "version", None),
        header=template.fixed_content.get("header"), footer=template.fixed_content.get("footer"),
    )
    if kind in ("inspection", "completion"):
        stamp = source.finalized_at or source.submitted_at
        if stamp:
            data["date"] = stamp.astimezone(zone)
    if machine:
        snapshot = machine.equipment_snapshot or {}
        parts = []
        for key in (
            "equipment_type", "brand", "model_name", "customer_asset_number",
            "serial_number",
        ):
            # Match the portal's snapshot precedence. Admin-created jobs can
            # have no snapshot; older snapshots can also omit individual keys.
            if key in snapshot:
                value = snapshot[key]
            elif key == "equipment_type":
                value = machine.equipment.equipment_type.name
            else:
                value = getattr(machine.equipment, key)
            if value:
                parts.append(f"S/N: {value}" if key == "serial_number" else str(value))
        data["equipment"] = " · ".join(parts)
    if kind in ("quotation", "invoice"):
        data.update(currency=source.currency, subtotal=source.subtotal, discount=source.discount,
                    tax=source.tax_amount, total=source.total)
    if kind == "quotation":
        data.update(summary=source.customer_summary, estimate=source.estimated_completion_text,
                    terms=source.terms, date=source.sent_at.astimezone(zone) if source.sent_at else None,
                    expires=source.expires_at.astimezone(zone) if source.expires_at else None)
    elif kind == "invoice":
        data.update(date=source.issue_date, due=source.due_date)
        if source.status == "issued":
            data.update(bank=job.region.bank_details, qr=job.region.payment_qr)
    elif kind == "inspection":
        data.update(issue=machine.reported_issue, remarks=source.remarks)
    elif kind == "completion":
        data.update(summary=source.work_summary, condition=source.final_condition,
                    extra=source.out_of_scope_notes)
    return data
