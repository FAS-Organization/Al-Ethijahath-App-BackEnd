document.addEventListener("DOMContentLoaded", () => {
    const total = document.querySelector("[data-line-total]");
    if (!total) return;
    const quantity = total.form.elements.namedItem("quantity");
    const price = total.form.elements.namedItem("unit_price");

    function scaled(value, places, maxDigits) {
        const match = /^\+?(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i.exec(value);
        if (!match || !(match[1] || match[2])) return null;
        const fraction = match[2] || "";
        const digits = (match[1] + fraction).replace(/^0+/, "");
        if (!digits) return 0n;
        const shift = places + Number(match[3] || 0) - fraction.length;
        if (shift < 0 || digits.length + shift > maxDigits) return null;
        return BigInt(digits) * 10n ** BigInt(shift);
    }

    function update() {
        const thousandths = scaled(quantity.value, 3, 12);
        const priceCents = scaled(price.value, 2, 16);
        if (thousandths === null || thousandths === 0n || priceCents === null) {
            total.value = "";
            return;
        }
        // Integer arithmetic keeps half-cent rounding exact.
        const cents = (thousandths * priceCents + 500n) / 1000n;
        total.value = `${cents / 100n}.${String(cents % 100n).padStart(2, "0")}`;
    }

    quantity.addEventListener("input", update);
    price.addEventListener("input", update);
    update();
});
