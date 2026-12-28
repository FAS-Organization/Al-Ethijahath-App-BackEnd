"use strict";
document.addEventListener("DOMContentLoaded", () => {
  const input = document.getElementById("id_receipt");
  const panel = document.getElementById("finance-receipt-preview");
  if (!input || !panel) return;
  const image = panel.querySelector("img");
  let url = null;
  function reset() {
    if (url) URL.revokeObjectURL(url);
    url = null;
    image.removeAttribute("src");
    panel.hidden = true;
  }
  input.addEventListener("change", () => {
    reset();
    const file = input.files && input.files[0];
    if (!file || file.size > 8 * 1024 * 1024 ||
        !["image/jpeg", "image/png", "image/webp"].includes(file.type)) return;
    url = URL.createObjectURL(file);
    image.src = url;
    panel.hidden = false;
  });
  image.addEventListener("error", reset);
  window.addEventListener("pagehide", reset);
});
