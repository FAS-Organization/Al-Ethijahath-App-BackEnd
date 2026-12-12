document.addEventListener("DOMContentLoaded", () => {
    const action = document.querySelector('[data-visit-field="action"] select');
    if (!action || !action.form) return;
    const fields = [
        ["date", "alternative"],
        ["start", "confirm"],
        ["end", "confirm"],
    ];
    function refresh() {
        for (const [name, relevantAction] of fields) {
            const row = action.form.querySelector(`[data-visit-field="${name}"]`);
            const input = action.form.elements.namedItem(name);
            if (!row || !input) continue;
            const visible = action.value === relevantAction;
            row.hidden = !visible;
            input.disabled = !visible;
            input.required = visible;
        }
    }
    action.addEventListener("change", refresh);
    refresh();
});
