document.addEventListener("DOMContentLoaded", () => {
    const order = document.querySelector("input[data-order-parent]");
    if (!order || !order.form) return;
    const parent = order.form.elements.namedItem(order.dataset.orderParent);
    if (!parent) return;

    const automatic = document.createElement("input");
    automatic.type = "hidden";
    automatic.name = "auto_display_order";
    automatic.value = order.dataset.orderAutomatic === "yes" ? "1" : "0";
    order.form.appendChild(automatic);

    function suggest() {
        if (automatic.value !== "1") return;
        const selected = parent.selectedOptions[0];
        order.value = parent.value ? (selected?.dataset.nextDisplayOrder || "") : "";
    }

    order.addEventListener("input", () => {
        automatic.value = order.value === "" ? "1" : "0";
    });
    parent.addEventListener("change", suggest);
    if (window.django?.jQuery) {
        django.jQuery(parent).on("change", (event, internal) => {
            if (!internal && !event.originalEvent) suggest();
        });
    }
    suggest();
});
