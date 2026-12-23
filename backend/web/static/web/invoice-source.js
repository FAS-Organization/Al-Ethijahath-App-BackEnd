document.addEventListener("DOMContentLoaded", () => {
    const source = document.getElementById("id_quotation_line");
    if (!source) return;
    const form = source.form;
    const fields = ["description", "quantity", "unit_price"];
    const category = document.getElementById("id_category");
    if (!category || fields.some(name => !form.elements.namedItem(name))) return;
    const categoryCopy = document.createElement("input");
    categoryCopy.type = "hidden";
    categoryCopy.name = "category";
    categoryCopy.disabled = true;
    form.appendChild(categoryCopy);
    let previous = "";
    function sync() {
        const option = source.selectedOptions[0];
        const linked = !!(source.value && option?.dataset.sourceQuantity);
        for (const name of fields) {
            const input = form.elements.namedItem(name);
            const dataKey = "source" + name.split("_").map(word => word[0].toUpperCase() + word.slice(1)).join("");
            if (linked) input.value = option.dataset[dataKey];
            else if (previous) input.value = name === "quantity" ? "1" : "";
            input.readOnly = linked;
            input.dispatchEvent(new Event("input", {bubbles: true}));
        }
        if (linked) category.value = categoryCopy.value = option.dataset.sourceCategory;
        else if (previous) category.value = "";
        category.disabled = linked;
        categoryCopy.disabled = !linked;
        previous = linked ? source.value : "";
    }
    source.addEventListener("change", sync);
    // Related-choice refresh replaces options without a native change event.
    new MutationObserver(sync).observe(source, {childList: true});
    sync();
});
