const test = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");

test("report search isolates sections and restores every row on clear", () => {
  const rows = ["Fuel", "Repair"].map(textContent => ({ cells: [{ textContent }] }));
  const output = {}, label = { hidden: true };
  let filter;
  const input = {
    value: "", closest: () => label,
    addEventListener: (event, handler) => { filter = handler; },
  };
  const section = {
    querySelector: key => key === "output" ? output : input,
    querySelectorAll: () => rows,
  };
  const document = { querySelectorAll: () => [section, { querySelector: () => null }] };
  vm.runInNewContext(fs.readFileSync(require.resolve("../static/finance/statement.js"), "utf8"), { document });
  assert.equal(label.hidden, false);
  input.value = " FUEL ";
  filter();
  assert.deepEqual(rows.map(row => row.hidden), [false, true]);
  assert.match(output.textContent, /1 of 2/);
  input.value = "";
  filter();
  assert.deepEqual(rows.map(row => row.hidden), [false, false]);
});
