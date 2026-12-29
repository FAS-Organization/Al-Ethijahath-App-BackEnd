"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const form = document.getElementById("finance-reimbursement-form");
  if (!form) return;
  const method = form.querySelector('[name="payment_method"]');
  const row = form.querySelector('[data-field="reference"]');
  const input = row.querySelector("input");
  const label = row.querySelector("label");
  const cash = document.getElementById("fin-cash-reference");
  function refresh() {
    const isCash = method.value === "cash";
    const needsRef = ["bank_transfer", "cheque"].includes(method.value);
    const hasError = Boolean(row.querySelector(".errorlist"));
    row.hidden = !(needsRef || hasError);
    input.disabled = !needsRef && !hasError;
    input.required = needsRef;
    cash.hidden = !isCash;
    label.textContent = method.value === "cheque" ? "Cheque number" :
      method.value === "bank_transfer" ? "Bank transaction reference" : "Payment reference";
  }
  method.addEventListener("change", refresh);
  window.addEventListener("pageshow", refresh);
  refresh();
});
