"use strict";
(() => {
  function cents(value) {
    const [whole, fraction = ""] = String(value || "0").split(".");
    if (!/^\d*(?:\.\d{0,2})?$/.test(value || "")) return null;
    return BigInt(whole || "0") * 100n + BigInt(fraction.padEnd(2, "0"));
  }
  function money(n) {
    if (n < 0n) return "-" + money(-n);
    return String(n / 100n) + "." + String(n % 100n).padStart(2, "0");
  }
  function salary([basic, allowances, overtime, bonus, employer, deductions]) {
    const gross = basic + allowances + overtime + bonus;
    return [gross, gross - deductions, gross + employer];
  }
  if (typeof document === "undefined") {
    module.exports = { cents, money, salary };
    return;
  }
  const get = name => document.getElementById("id_" + name);
  const payroll = document.getElementById("salary-estimate");
  if (payroll) {
    const fields = ["basic", "allowances", "overtime", "bonus", "employer", "deductions"].map(get);
    function updateSalary() {
      const values = fields.map(field => cents(field.value));
      payroll.textContent = "";
      if (values.includes(null)) return;
      const [gross, net, cost] = salary(values).map(money);
      payroll.textContent = payroll.dataset.currency + " · Gross " + gross +
        " · Take-home " + net + " · Employer cost " + cost;
    }
    fields.forEach(field => field.addEventListener("input", updateSalary));
    updateSalary();
  }
  const output = document.getElementById("claim-estimate");
  if (!output) return;
  const box = document.getElementById("workshop-costs");
  const use = document.getElementById("use-workshop-total");
  const inputs = ["parts_cost", "labour_cost", "other_cost"].map(get);
  const category = get("category"), amount = get("amount"), litres = get("litres");
  function update() {
    const workshop = ["vehicle_maintenance", "vehicle_repair"].includes(category.value);
    box.hidden = !workshop;
    inputs.forEach(input => { input.disabled = !workshop; });
    use.hidden = true;
    output.textContent = "";
    const currency = output.dataset.currency;
    if (workshop && inputs.some(field => field.value)) {
      const values = inputs.map(field => cents(field.value));
      if (values.includes(null)) return;
      const sum = values.reduce((a, b) => a + b);
      use.hidden = sum <= 0n || sum === cents(amount.value);
      use.dataset.total = money(sum);
      output.textContent = "Workshop total · " + currency + " " + money(sum);
    } else if (category.value === "fuel" && +litres.value > 0 && +amount.value > 0) {
      output.textContent = currency + " " + (+amount.value / +litres.value).toFixed(3) + " per litre";
    }
  }
  use.addEventListener("click", () => {
    amount.value = use.dataset.total;
    amount.dispatchEvent(new Event("input", { bubbles: true }));
  });
  category.addEventListener("change", update);
  [amount, litres, ...inputs].forEach(input => input.addEventListener("input", update));
  update();
})();
