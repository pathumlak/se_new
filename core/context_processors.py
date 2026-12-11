from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.urls import resolve, reverse

from .notifications import build_notifications


def current_role(request):
    """Expose the signed-in user's role to every template as `current_role`.

    Anonymous users get None, so templates can guard with a plain
    `{% if current_role == 'super_admin' %}` without raising.
    """
    user = getattr(request, "user", None)
    role = getattr(user, "role", None) if user and user.is_authenticated else None
    from .permissions import PERMISSION_REGISTRY, permission_candidates
    grants = set(user.erp_permission_assignments.filter(permission__is_active=True).values_list("permission__codename", flat=True)) if role else set()
    permissions = {row[1] for row in PERMISSION_REGISTRY if role == "super_admin" or grants.intersection(permission_candidates(row[1]))}
    return {
        "current_role": role,
        "is_super_admin": role == "super_admin",
        "erp_permissions": permissions,
    }


def cash_drawer_balance(request):
    """Expose the live drawer balance to every template, for the topbar pill.

    Anonymous users (just the login page) get None so it can skip rendering
    without touching the database.
    """
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated and user.has_erp_permission("cash_drawer.view")):
        return {"cash_balance": None}

    # Deferred for the same reason as the import in `notifications` below:
    # views.py imports decorators.py imports models.py, so importing views at
    # module load time here would be a cycle.
    from .views import _cash_drawer_balance

    return {"cash_balance": _cash_drawer_balance()}


def notifications(request):
    """The topbar bell feed, computed per request.

    Anonymous or the login page → empty payload; there is no bell to render
    there and touching the queries wastes a round-trip on the sign-in path.
    """
    user = getattr(request, "user", None)
    if not (user and user.is_authenticated):
        return {"notifications": [], "notification_count": 0}

    #: CHEQUE_WARNING_DAYS and ORDER_FOLLOWUP_DAYS are defined in views.py;
    #: recomputing them here would risk drift, but importing views at module
    #: import time creates a cycle through decorators → models → views.
    #: Defer the import.
    from .views import CHEQUE_WARNING_DAYS, ORDER_FOLLOWUP_DAYS

    visible, _total = build_notifications(
        request.session,
        low_threshold=settings.LOW_STOCK_THRESHOLD,
        warning_days=CHEQUE_WARNING_DAYS,
        order_followup_days=ORDER_FOLLOWUP_DAYS,
    )
    from .permissions import can_access
    accessible = []
    for item in visible:
        parsed_url = urlsplit(item["url"])
        route = resolve(parsed_url.path).url_name
        if can_access(user, route):
            accessible.append(item)
            continue
        if item["kind"] == "low_stock":
            product_ids = parse_qs(parsed_url.query).get("product_id", [])
            if product_ids:
                item["url"] = reverse("core:product_prices", args=[product_ids[0]])
                if can_access(user, "product_prices"):
                    accessible.append(item)
    visible = accessible
    from .notifications import read_signature
    reads = user.notification_reads or {}
    for item in visible:
        item["is_read"] = reads.get(item["key"]) == read_signature(item)
    return {
        "notifications": visible,
        "notification_count": sum(not item["is_read"] for item in visible),
    }
