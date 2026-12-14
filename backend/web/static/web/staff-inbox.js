(() => {
    const bell = document.getElementById("staff-bell");
    if (!bell) return;
    document.addEventListener("click", event => {
        if (!bell.contains(event.target)) bell.open = false;
    });
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && bell.open) {
            bell.open = false;
            bell.querySelector("summary").focus();
        }
    });
    let busy = false;
    async function refresh() {
        if (busy || document.hidden || bell.open || bell.matches(":focus-within")) return;
        busy = true;
        try {
            const response = await fetch(bell.dataset.url, {redirect: "error", cache: "no-store"});
            if (!response.ok) return;
            const html = await response.text();
            if (!bell.open && !bell.matches(":focus-within")) bell.innerHTML = html;
        } catch {
            // Keep the server-rendered menu available if the network is down.
        } finally {
            busy = false;
        }
    }
    setInterval(refresh, 60000);
    document.addEventListener("visibilitychange", refresh);
})();
