(() => {
    const purpose = document.getElementById("id_purpose");
    const technician = document.getElementById("id_technician_id");
    if (!purpose || !technician) return;
    const warnings = document.querySelectorAll("[data-visit-purpose]");
    function update() {
        for (const warning of warnings) {
            warning.hidden = warning.dataset.visitPurpose !== purpose.value ||
                (technician.value !== "" && technician.value === warning.dataset.current);
        }
    }
    purpose.addEventListener("change", update);
    technician.addEventListener("change", update);
    window.addEventListener("pageshow", update);
    update();
})();
