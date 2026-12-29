// Run: node --test finance/qa/reimbursement-form.test.cjs
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "../static/finance/reimbursement-form.js"), "utf8");
function setup(value = "", error = false) {
  const listeners = {};
  const method = {value, addEventListener(event, cb) {listeners[event] = cb;}};
  const input = {disabled:false, required:false};
  const label = {textContent:""};
  const cash = {hidden:true};
  const row = {hidden:false, querySelector(s) {
    return s === "input" ? input : s === "label" ? label : error ? {} : null;
  }};
  const form = {querySelector(s) {return s.includes("payment_method") ? method : row;}};
  vm.runInNewContext(source, {document:{
    getElementById(id) {return id === "finance-reimbursement-form" ? form : cash;},
    addEventListener(event, cb) {cb();}
  }, window:{addEventListener() {}}});
  return {input,cash,row,label,select(v) {method.value=v;listeners.change();}};
}
test("cash automatically generates a reference, no manual input", () => {
  const a=setup();
  a.select("cash");
  assert.equal(a.cash.hidden,false);
  assert.equal(a.row.hidden,true);
  assert.equal(a.input.disabled,true);
  assert.equal(a.input.required,false);
});
test("bank and cheque require a reference and show the right label", () => {
  const a=setup("cash");
  a.select("bank_transfer");
  assert.equal(a.cash.hidden,true);
  assert.equal(a.row.hidden,false);
  assert.equal(a.input.required,true);
  assert.equal(a.input.disabled,false);
  assert.equal(a.label.textContent,"Bank transaction reference");
  a.select("cheque");
  assert.equal(a.label.textContent,"Cheque number");
  a.select("cash");
  assert.equal(a.input.disabled,true);
});
test("failed reference validation remains visible", () => {
  const a=setup("bank_transfer",true);
  assert.equal(a.row.hidden,false);
  assert.equal(a.input.required,true);
});
