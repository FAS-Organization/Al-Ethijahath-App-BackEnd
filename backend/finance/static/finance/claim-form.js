"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("finance-claim-form");
  if (!form) return;
  const rows = Object.fromEntries(Array.from(form.querySelectorAll("[data-field]"),
    row => [row.dataset.field, row]));
  const control = name => rows[name].querySelector("input, select, textarea");
  const category = control("category");
  const vehicle = control("vehicle");
  const receipt = control("receipt");
  const details = document.getElementById("fin-category-details");
  const main = document.getElementById("fin-category-fields");
  const extra = document.getElementById("fin-extra-fields");
  const disclosure = document.getElementById("fin-claim-extra");
  const fields = [
    "subcategory", "vehicle", "vehicle_number", "vendor", "litres",
    "odometer", "job_equipment", "breakdown", "reference"
  ];
  const primary = {
    fuel: ["vehicle", "vehicle_number", "vendor", "litres", "odometer"],
    vehicle_maintenance: ["subcategory", "vehicle", "vehicle_number", "vendor", "odometer"],
    vehicle_repair: ["subcategory", "vehicle", "vehicle_number", "vendor", "odometer"],
    transport: [],
    parking: [],
    purchase: ["vendor", "job_equipment"],
    tools: ["vendor"],
    accommodation: ["vendor"],
    other: []
  };
  const optional = {
    fuel: ["subcategory", "breakdown", "job_equipment", "reference"],
    vehicle_maintenance: ["breakdown", "job_equipment", "reference"],
    vehicle_repair: ["breakdown", "job_equipment", "reference"],
    transport: ["subcategory", "vehicle", "vehicle_number", "vendor", "job_equipment", "reference"],
    parking: ["subcategory", "vehicle", "vehicle_number", "vendor", "job_equipment", "reference"],
    purchase: ["subcategory", "breakdown", "reference"],
    tools: ["subcategory", "breakdown", "job_equipment", "reference"],
    accommodation: ["subcategory", "job_equipment", "reference"],
    other: ["subcategory", "vendor", "job_equipment", "reference"]
  };
  const vendors = {
    fuel: "Fuel station",
    vehicle_maintenance: "Workshop or service centre",
    vehicle_repair: "Workshop or service centre",
    transport: "Transport provider",
    parking: "Parking or toll provider",
    purchase: "Supplier or shop",
    tools: "Supplier or shop",
    accommodation: "Hotel or accommodation provider"
  };
  const initialCategory = category.value;
  const hasValue = name => Boolean(control(name).value.trim());
  const hasError = name => Boolean(rows[name].querySelector(".errorlist"));
  const initialValues = new Set(fields.filter(hasValue));
  const setVisible = (name, visible) => {
    rows[name].hidden = !visible;
    control(name).disabled = !visible;
  };
  const hasChoices = name => control(name).options.length > 1;
  const vendorLabel = rows.vendor.querySelector("label");
  const refreshReceipt = () => {
    const hasNew = receipt.files && receipt.files.length > 0;
    const hasOld = form.dataset.currentReceipt === "yes";
    setVisible("missing_receipt_reason", hasError("missing_receipt_reason") || (!hasNew && !hasOld));
  };
  function refresh() {
    const selected = category.value;
    const same = selected === initialCategory;
    const mainFields = primary[selected] || [];
    const extraFields = optional[selected] || [];
    let mainCount = 0, extraCount = 0, openExtra = false;
    vendorLabel.textContent = (vendors[selected] || "Shop or provider") + " (optional)";
    for (const name of fields) {
      const error = hasError(name);
      // Keep previously saved or entered values visible on a correction / failed submission.
      const saved = same && initialValues.has(name) && hasValue(name);
      let isMain = mainFields.includes(name);
      let visible = isMain || extraFields.includes(name) || saved || error;
      // Selected registered vehicles already supply the plate on the server.
      if (name === "vehicle_number" && vehicle.value && !error) visible = false;
      if (name === "subcategory" && !hasChoices(name) && !saved && !error) visible = false;
      if (name === "job_equipment" && !isMain && !hasChoices(name) && !saved && !error) visible = false;
      // Never conceal server-side validation errors.
      if (error && !isMain) openExtra = true;
      const target = isMain ? main : extra;
      target.appendChild(rows[name]);
      setVisible(name, visible);
      if (visible) {
        if (isMain) mainCount++;
        else {
          extraCount++;
          if (saved || error) openExtra = true;
        }
      }
    }
    details.hidden = mainCount === 0;
    disclosure.hidden = extraCount === 0;
    if (openExtra) disclosure.open = true;
    refreshReceipt();
  }
  disclosure.open = false;
  category.addEventListener("change", refresh);
  vehicle.addEventListener("change", refresh);
  receipt.addEventListener("change", refreshReceipt);
  // Restore the correct display when navigating back with browser form history.
  window.addEventListener("pageshow", refresh);
  refresh();
});
