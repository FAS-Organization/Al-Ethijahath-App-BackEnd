"use strict";
document.querySelectorAll(".pl-table").forEach(section => {
  const input = section.querySelector("input[type=search]");
  if (!input) return;
  const output = section.querySelector("output");
  const rows = Array.from(section.querySelectorAll("tbody tr"));
  const texts = rows.map(row => Array.from(row.cells, cell => cell.textContent)
    .join(" ").toLowerCase());
  function filter() {
    const query = input.value.toLowerCase().trim();
    let matches = 0;
    rows.forEach((row, index) => {
      row.hidden = !texts[index].includes(query);
      if (!row.hidden) matches++;
    });
    output.textContent = query ? matches + " of " + rows.length + " rows · totals and downloads unchanged" : "";
  }
  input.closest("label").hidden = false;
  input.addEventListener("input", filter);
  filter();
});
