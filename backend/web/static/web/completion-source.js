document.addEventListener("DOMContentLoaded", () => {
    const source = document.getElementById("id_quotation_item");
    const finding = document.getElementById("id_finding");
    if (!source || !finding) return;

    const links = [...(finding.closest(".related-widget-wrapper")?.querySelectorAll(".related-widget-wrapper-link") || [])];
    const linkDisplays = links.map(link => link.style.display);
    function lockLinks(locked) {
        links.forEach((link, index) => {
            link.style.display = locked ? "none" : linkDisplays[index];
        });
    }

    // The source is deliberately hidden on saved work items.
    // Keep their existing server-side edit restrictions intact.
    if (source.tagName !== "SELECT") {
        if (finding.disabled) lockLinks(true);
        return;
    }

    const fields = source.form.elements;
    const previous = {};
    let wasLocked = false;

    function syncFinding() {
        const locked = Boolean(source.value);
        const data = source.selectedOptions[0]?.dataset || {};
        const value = locked ? data.finding || "" : "";
        for (const option of [...finding.options]) {
            if (option.dataset.quotationFinding && (!locked || option.value !== value)) {
                option.remove();
            }
        }
        if (locked) {
            // An approved source can refer to a finding from another technician's
            // inspection. Display that source only while locked, without adding
            // it to the choices for manual entry.
            if (value && ![...finding.options].some(option => option.value === value)) {
                const option = new Option(data.component, value);
                option.dataset.quotationFinding = "1";
                finding.add(option);
            }
            finding.value = value;
        } else if (wasLocked) {
            finding.value = "";
        }
        finding.disabled = locked;
        lockLinks(locked);
        wasLocked = locked;
    }

    function fill() {
        const data = source.selectedOptions[0]?.dataset || {};
        for (const [name, value] of [["component", data.component], ["work_performed", data.work]]) {
            const field = fields.namedItem(name);
            if (!field.value || field.value === previous[name]) {
                field.value = value || "";
                previous[name] = field.value;
            }
        }
        syncFinding();
    }

    source.addEventListener("change", fill);
    fields.namedItem("card").addEventListener("change", () => {
        source.value = "";
        fill();
    });

    // The related-choice loader replaces options after an asynchronous card
    // change. Reconcile the lock with the final choices, including failed POSTs.
    const observer = new MutationObserver(syncFinding);
    observer.observe(source, {childList: true});
    observer.observe(finding, {childList: true});
    syncFinding();
});
