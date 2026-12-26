"""Testable employee admin appearance; no portal workflow dependencies."""
from django.templatetags.static import static

UNFOLD = {
    "SITE_TITLE": "Al-Ethijahath | Employee portal",
    "SITE_HEADER": "Al-Ethijahath",
    "SITE_SUBHEADER": "Employee operations",
    "SITE_URL": None,
    "SITE_LOGO": lambda request: static("web/staff-logo.png"),
    "SITE_SYMBOL": "engineering",
    "SHOW_BACK_BUTTON": True,
    "BORDER_RADIUS": "8px",
    "COLORS": {
        "base": dict(zip(
            ("50", "100", "200", "300", "400", "500", "600", "700", "800", "900", "950"),
            ("#f6f4ed", "#f8f5ef", "#e8e1d9", "#d2c8c0", "#a79a91", "#746963",
             "#605550", "#44363a", "#332b2d", "#211d1e", "#171415"),
        )),
        "primary": dict(zip(
            ("50", "100", "200", "300", "400", "500", "600", "700", "800", "900", "950"),
            ("#fff4f2", "#f6e8e5", "#f1d3cc", "#ed9299", "#d6676d", "#b22222",
             "#a31822", "#8f000d", "#6e1b1b", "#51191d", "#3b252b"),
        )),
    },
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": True,
        "navigation": "web.staff_dashboard.navigation",
    },
    "GLOBAL_CALLBACK": "web.staff_dashboard.global_context",
    "DASHBOARD_CALLBACK": "web.staff_dashboard.dashboard",
    "STYLES": [lambda request: static("web/staff-dashboard.css"),
               lambda request: static("web/staff-inbox.css")],
    "SCRIPTS": [],
}
