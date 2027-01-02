"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const input = document.getElementById("id_receipt");
  const panel = document.getElementById("finance-receipt-preview");
  if (!input || !panel) return;
  const urls = [];
  function reset() {
    panel.replaceChildren();
    while (urls.length) URL.revokeObjectURL(urls.pop());
    panel.hidden = true;
  }
  function refresh() {
    reset();
    const files = Array.from(input.files || []);
    if (!files.length) return;
    panel.hidden = false;
    if (files.length > 4) {
      panel.textContent = "Select up to four receipts.";
      return;
    }
    for (const file of files) {
      const item = document.createElement("figure");
      const label = document.createElement("figcaption");
      label.textContent = file.name;
      if (file.size > 8 * 1024 * 1024) {
        label.textContent += " · exceeds 8 MB";
      } else if (["image/jpeg", "image/png", "image/webp"].includes(file.type)) {
        const image = document.createElement("img");
        image.alt = "Receipt preview";
        image.addEventListener("error", () => image.remove());
        image.src = URL.createObjectURL(file);
        urls.push(image.src);
        item.append(image);
      }
      item.append(label);
      panel.append(item);
    }
  }
  input.addEventListener("change", refresh);
  window.addEventListener("pagehide", reset);
  window.addEventListener("pageshow", refresh);
});
