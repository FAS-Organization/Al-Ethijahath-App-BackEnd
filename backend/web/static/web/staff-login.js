(() => {
    const form = document.getElementById("login-form");
    if (!form) return;
    const username = form.elements.namedItem("username");
    const password = form.elements.namedItem("password");
    const toggle = form.querySelector(".ae-toggle-pass");

    if (username) username.placeholder = "name@company.com";
    if (!password || !toggle) return;
    password.placeholder = "Enter your password";
    toggle.hidden = false;
    toggle.addEventListener("click", () => {
        const show = password.type === "password";
        password.type = show ? "text" : "password";
        toggle.textContent = show ? "Hide" : "Show";
        toggle.setAttribute("aria-label", show ? "Hide password" : "Show password");
        toggle.setAttribute("aria-pressed", String(show));
    });
})();
