document.addEventListener("DOMContentLoaded", () => {
    const equipment = document.getElementById("id_job_equipment");
    const report = document.getElementById("id_inspection_report");

    if (!equipment || !report) {
        return;
    }

    const allOptions = Array.from(report.options);

    function filterReports() {
        const selectedReport = report.value;
        const matchingOptions = allOptions.filter((option) =>
            option.value === "" || option.dataset.jobEquipmentId === equipment.value
        );

        report.replaceChildren(...matchingOptions);
        report.value = selectedReport;

        if (report.selectedIndex === -1) {
            report.selectedIndex = 0;
        }
    }

    equipment.addEventListener("change", filterReports);
    filterReports();
});