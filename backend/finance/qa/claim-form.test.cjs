// Test the actual category-visibility script using a minimal DOM adapter.
// Run: node --test finance/qa/claim-form.test.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const path = require("node:path");

const source = fs.readFileSync(path.join(__dirname, "../static/finance/claim-form.js"), "utf8");
const fieldNames = [
  "category", "amount", "incurred_on", "description", "subcategory",
  "vehicle", "vehicle_number", "vendor", "litres", "odometer",
  "job_equipment", "funding", "payment_method", "receipt",
  "missing_receipt_reason", "breakdown", "reference"
];
function setup(values = {}, errors = [], existingReceipt = false) {
  const main = { hidden: false, appendChild(row) { row.parentElement = this; } };
  const extra = { hidden: false, appendChild(row) { row.parentElement = this; } };
  const details = { hidden: false };
  const disclosure = { hidden: false, open: true };
  const controls = Object.fromEntries(fieldNames.map(name => [name, {
    value: values[name] || "", disabled: false, files: [],
    options: [{}, {}], listeners: {},
    addEventListener(event, handler) { this.listeners[event] = handler; },
    change(value) { this.value = value; this.listeners.change?.(); }
  }]));
  const rows = Object.fromEntries(fieldNames.map(name => {
    const label = { textContent: "" };
    return [name, {
      dataset: {field: name}, hidden: false, parentElement: main,
      querySelector(selector) {
        if (selector === ".errorlist") return errors.includes(name) ? {} : null;
        if (selector === "label") return label;
        return controls[name];
      },
      label
    }];
  }));
  const items = {
    "finance-claim-form": {
      dataset: {currentReceipt: existingReceipt ? "yes" : "no"},
      querySelectorAll() { return Object.values(rows); }
    },
    "fin-category-details": details, "fin-category-fields": main,
    "fin-extra-fields": extra, "fin-claim-extra": disclosure
  };
  vm.runInNewContext(source, {
    document: {
      getElementById(id) { return items[id]; },
      addEventListener(event, cb) { cb(); }
    },
    window: {addEventListener() {}}
  });
  return {
    rows, controls, main, extra, disclosure, details,
    selected(category) { controls.category.change(category); },
    shown(name) { return !rows[name].hidden && !controls[name].disabled; },
    inMain(name) { return rows[name].parentElement === main && !rows[name].hidden; }
  };
}

test("all nine categories show only relevant fields and keep essential fields", () => {
  const a = setup();
  assert.equal(a.shown("litres"), false);
  for (const category of [
    "fuel", "vehicle_maintenance", "vehicle_repair", "transport", "parking",
    "purchase", "tools", "accommodation", "other"
  ]) {
    a.selected(category);
    for (const common of ["category", "description", "amount", "incurred_on",
      "funding", "payment_method", "receipt"]) assert.equal(a.shown(common), true);
    assert.equal(a.shown("litres"), category === "fuel");
    assert.equal(a.inMain("vehicle"), ["fuel","vehicle_maintenance","vehicle_repair"].includes(category));
    assert.equal(a.inMain("subcategory"), ["vehicle_maintenance","vehicle_repair"].includes(category));
    assert.equal(a.inMain("job_equipment"), category === "purchase");
    assert.equal(a.rows.reference.parentElement, a.extra);
    assert.equal(a.disclosure.open, false);
  }
});

test("fuel value excluded after switching to maintenance; active vehicle replaces plate", () => {
  const a = setup();
  a.selected("fuel");
  a.controls.litres.value = "35";
  a.selected("vehicle_maintenance");
  assert.equal(a.controls.litres.disabled, true);
  assert.equal(a.inMain("vehicle_number"), true);
  a.controls.vehicle.change("42");
  assert.equal(a.shown("vehicle_number"), false);
  a.controls.vehicle.change("");
  assert.equal(a.inMain("vehicle_number"), true);
  assert.equal(a.rows.vendor.label.textContent, "Workshop or service centre (optional)");
});

test("receipt reason is shown only when a receipt is unavailable, with error recovery", () => {
  const a = setup({category: "other"});
  assert.equal(a.shown("missing_receipt_reason"), true);
  a.controls.receipt.files = [{}];
  a.controls.receipt.listeners.change();
  assert.equal(a.shown("missing_receipt_reason"), false);
  a.controls.receipt.files = [];
  a.controls.receipt.listeners.change();
  assert.equal(a.shown("missing_receipt_reason"), true);
  const existing = setup({category:"other"}, [], true);
  assert.equal(existing.shown("missing_receipt_reason"), false);
  const invalid = setup({category:"vehicle_maintenance"}, ["vehicle_number","missing_receipt_reason"]);
  assert.equal(invalid.shown("vehicle_number"), true);
  assert.equal(invalid.shown("missing_receipt_reason"), true);
});

test("corrections preserve historical optional values; errors unhide relevant fields", () => {
  const a = setup({category:"vehicle_maintenance", litres:"4.50", reference:"REF-KEEP", breakdown:"Oil and filter"});
  for (const name of ["litres","reference","breakdown"]) {
    assert.equal(a.shown(name), true);
    assert.equal(a.rows[name].parentElement, a.extra);
  }
  assert.equal(a.disclosure.open, true);
  const b = setup({category:"other"}, ["vehicle_number"]);
  assert.equal(b.shown("vehicle_number"), true);
  assert.equal(b.disclosure.open, true);
});
