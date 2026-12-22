document.addEventListener("DOMContentLoaded", () => {
    const children = [...document.querySelectorAll("select[data-depends-on]")];
    if (!children.length) return;
    const form = children[0].form;
    const names = child => child.dataset.dependsOn.split(" ");
    let generation = 0;
    let loading = false;

    async function refresh(event) {
        if (!children.some(child => names(child).includes(event.target.name))) return;
        const current = ++generation;
        loading = true;
        try {
            const url = new URL(window.location.href);
            for (const child of children) {
                child.dataset.refreshPending = "1";
                for (const name of names(child)) {
                    url.searchParams.set("choice_" + name, form.elements.namedItem(name).value);
                }
            }
            const response = await fetch(url, {cache: "no-store"});
            if (!response.ok) throw Error();
            const page = new DOMParser().parseFromString(await response.text(), "text/html");
            if (current !== generation) return;
            for (const child of children) {
                const fresh = page.getElementById(child.id);
                if (!fresh) throw Error();
                const previous = child.value;
                child.replaceChildren(...fresh.options);
                child.value = previous;
                if (!child.value && fresh.dataset.selectSole && [...child.options].filter(o => o.value).length === 1) {
                    child.value = [...child.options].find(o => o.value).value;
                }
                if (child.selectedIndex < 0) child.value = "";
                // Keep Django's view/change links in sync with the selected option.
                if (window.django?.jQuery) django.jQuery(child).trigger("change", [true]);
                delete child.dataset.refreshPending;
            }
        } catch {
            if (current === generation) window.alert("Could not refresh related choices. Change the selection to retry.");
        } finally {
            if (current === generation) loading = false;
        }
    }
    form.addEventListener("change", refresh);
    // Django's related-object popup sends its change event through jQuery.
    if (window.django?.jQuery) django.jQuery(form).on("change", (e, internal) => {
        if (!internal && !e.originalEvent) refresh(e);
    });
    form.addEventListener("submit", event => {
        if (loading || children.some(child => child.dataset.refreshPending)) event.preventDefault();
    });
});
