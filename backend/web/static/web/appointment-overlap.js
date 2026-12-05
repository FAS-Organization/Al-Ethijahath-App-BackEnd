document.addEventListener("DOMContentLoaded", () => {
    const anchor = document.querySelector("[data-appointment-overlap-url]");
    if (!anchor?.form) return;

    const form = anchor.form;
    let checking = false;
    let checked = false;

    function lookupUrl() {
        const fields = new FormData(form);
        const url = new URL(anchor.dataset.appointmentOverlapUrl, window.location.href);
        let names;
        if (anchor.dataset.requestId) {
            if (fields.get("action") !== "confirm") return null;
            url.searchParams.set("request_id", anchor.dataset.requestId);
            names = ["start", "end"];
        } else {
            if (!fields.get("technician")) return null;
            url.searchParams.set("appointment_id", anchor.dataset.appointmentId);
            names = [
                "technician", "status", "scheduled_start_0", "scheduled_start_1",
                "scheduled_end_0", "scheduled_end_1",
            ];
        }
        for (const name of names) {
            const value = fields.get(name);
            if (!value) return null;
            url.searchParams.set(name, value);
        }
        return url.href;
    }

    form.addEventListener("submit", async event => {
        if (checked || event.defaultPrevented) return;
        const url = lookupUrl();
        if (!url) return;

        event.preventDefault();
        if (checking) return;
        checking = true;
        let conflicts = [];
        try {
            const response = await fetch(url, {signal: AbortSignal.timeout(4000)});
            if (response.ok) ({conflicts} = await response.json());
        } catch {
            // Availability is advisory. If the check fails, allow the original action.
        } finally {
            checking = false;
        }
        if (url !== lookupUrl()) return;
        if (conflicts.length && !window.confirm(
            "This technician has overlapping visits:\n\n" + conflicts.join("\n") +
            "\n\nContinue with these times?"
        )) return;

        checked = true;
        try {
            form.requestSubmit(event.submitter || undefined);
        } finally {
            checked = false;
        }
    });
});
