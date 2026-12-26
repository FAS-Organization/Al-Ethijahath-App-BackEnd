document.querySelectorAll("[data-rental-quantity]").forEach(input => {
    const step = direction => {
        const min = Number(input.min);
        const max = Number(input.max);
        const quantity = Number(input.value || min);
        input.value = Math.min(max, Math.max(min, quantity + direction));
        input.dispatchEvent(new Event("change", {bubbles: true}));
    };
    for (const direction of [-1, 1]) {
        const button = document.createElement("button");
        button.type = "button";
        button.textContent = direction < 0 ? "−" : "+";
        button.setAttribute("aria-label", (direction < 0 ? "Decrease " : "Increase ") + input.labels[0].textContent);
        button.addEventListener("click", () => step(direction));
        if (direction < 0) input.before(button);
        else input.after(button);
    }
});
