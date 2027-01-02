const test = require("node:test");
const assert = require("node:assert/strict");
const { cents, money, salary } = require("../static/finance/costs.js");

test("workshop cents stay exact", () => {
  assert.equal(money(cents("100.1") + cents("0.20") + cents("")), "100.30");
  assert.equal(money(cents("99999999999999.99")), "99999999999999.99");
});
test("invalid costs do not silently round", () => {
  for (const bad of ["-1", "0.001", "1e2", "abc"]) assert.equal(cents(bad), null);
});
test("deductions only reduce take-home pay", () => {
  const values = ["1600", "100", "50", "10", "80", "25"].map(cents);
  assert.deepEqual(salary(values).map(money), ["1760.00", "1735.00", "1840.00"]);
});
