from .settlement_views import customer_settle
from .payment_display import consolidate_ledger_payments, cash_drawer_rows

import hmac
import json
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import (
    Case,
    Count,
    OuterRef,
    DecimalField,
    ExpressionWrapper,
    F,
    Max,
    ProtectedError,
    Q,
    Subquery,
    Sum,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Greatest
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.formats import date_format
from django.utils.text import slugify
from django.views.decorators.http import require_GET, require_POST

from .decorators import super_admin_required, task_permission_required
from .permissions import ASSIGNABLE_CODES, with_required_views, permission_candidates
from .notifications import dismiss as dismiss_notification
from .utils import get_month_filter
from .forms import (
    BillEditReasonForm,
    BillingSettingsForm,
    BillPaymentForm,
    CashDrawerAdjustForm,
    CashDrawerEditForm,
    CashDrawerInForm,
    CashDrawerOutForm,
    CategoryForm,
    ChequeForm,
    CustomerBalanceAdjustmentForm,
    CustomerForm,
    CustomerPriceForm,
    CustomerSettlementForm,
    DailyOtherWorkForm,
    MachineForm,
    MaterialForm,
    MaterialPurchaseHeaderForm,
    MaterialSupplierForm,
    MaterialWeighEntryForm,
    OrderHeaderForm,
    OpeningBalanceEditForm,
    PettyCashExpenseForm,
    PettyCashReimbursementForm,
    ProductForm,
    ProductionEntryForm,
    ProductQuickForm,
    ProfileDetailsForm,
    ProfilePasswordForm,
    PaymentEditForm,
    RiderForm,
    SetUserPasswordForm,
    StockAdjustmentForm,
    SupplierOrderHeaderForm,
    SupplierBillPaymentForm,
    SupplierQuickForm,
    UserCreateForm,
    UserEditForm,
    VehicleForm,
    VehicleTripForm,
)
from .models import (
    AuditLog,
    Bill,
    BillEditAudit,
    BillingSettings,
    BillItem,
    CashDrawer,
    CashTransfer,
    Category,
    Cheque,
    ChequeReceivedDateEditAudit,
    Customer,
    CustomerSettlement,
    CustomerBalanceAdjustment,
    CustomerOpeningBalanceEditAudit,
    CustomerPrice,
    CustomerReturn,
    CustomerReturnItem,
    DailyMachineRun,
    DailyOtherWork,
    HeldBill,
    Machine,
    Material,
    MaterialPurchase,
    MaterialPurchaseItem,
    MaterialSupplier,
    MaterialWeighEntry,
    Order,
    OrderItem,
    OversaleRecord,
    Payment,
    PaymentEditAudit,
    PaymentVoidAudit,
    PettyCashEntry,
    PettyCashFund,
    PettyCashReimbursement,
    Product,
    ProductionEntry,
    ReferenceCounter,
    Rider,
    StockAdjustment,
    SupplierOrder,
    SupplierOrderItem,
    SupplierBill,
    SupplierBillEditAudit,
    SupplierBillItem,
    SupplierBillPaymentDiscount,
    User,
    PermissionAssignment,
    PermissionAudit,
    PermissionDefinition,
    PermissionTemplate,
    Vehicle,
    VehicleTrip,
    generate_password,
)

#: A cheque is "maturing soon" this many days out.
CHEQUE_WARNING_DAYS = 3

#: How long after an order is marked Delivered before the topbar bell
#: reminds someone to follow up with the customer.
ORDER_FOLLOWUP_DAYS = 30

MONEY = DecimalField(max_digits=12, decimal_places=2)
ZERO = Decimal("0.00")

#: Bank accounts offered when recording a cash payment on a bill. Physical
#: cash is represented by the blank option; Senovka is the only bank account.
CASH_ACCOUNT_CHOICES = [
    (value, label) for value, label in Payment.Account.choices
]

#: The day the system went live. Every customer's balance the moment they were
#: created is treated as an opening balance carried in from before this date —
#: pre-system debt that has no bill or payment behind it in this database. The
#: ledger prints it as its first line so the running balance reconciles to the
#: customer's current balance instead of starting from zero.
SYSTEM_START_DATE = date(2026, 7, 1)

#: Prefix on ProductionEntry.reason for entries the bill-save path auto-created
#: to cover an oversell. _reverse_bill looks these up by prefix to undo them
#: when the bill is edited or deleted, and the stock ledger uses it to render
#: those rows distinctly. Do not change without a data migration.
OVERSALE_REASON_PREFIX = "Oversale —"


def _paginate(request, object_list, per_page=None):
    """One page of object_list, read off ?page=.

    get_page rather than page: ?page= arrives from bookmarks and hand-edited
    URLs as well as from the pager, so a missing, unparsable or out-of-range
    number lands on the nearest real page instead of raising.

    Takes a queryset or a list. A queryset is sliced in SQL and only the page
    is fetched; a list has already been built, so pass one only where the rows
    are computed in Python — a running balance has to see every earlier row,
    and cannot be worked out a page at a time.
    """
    paginator = Paginator(object_list, per_page or settings.PAGINATE_BY)
    return paginator.get_page(request.GET.get("page"))


def _is_super_admin(user):
    """Mirrors the check in `super_admin_required`, for views that stay open to
    managers but hand them a reduced form."""
    return getattr(user, "role", None) == User.Role.SUPER_ADMIN


def _warning_signature(today, cheques):
    """A key for one day's set of cheque warnings.

    The dashboard card can be dismissed, but a warning about money that hasn't
    arrived should not stay dismissed for ever. Keying the dismissal to the day
    and the exact cheques means it comes back tomorrow, and immediately if a
    different cheque starts maturing.
    """
    # Sorted, so the key identifies the set rather than the order it was listed
    # in — re-sorting the same warnings must not resurrect a dismissal.
    ids = ",".join(str(pk) for pk in sorted(cheque.pk for cheque in cheques))
    return f"{today.isoformat()}:{ids}"


def landing(request):
    """Public marketing page at /.

    Signed-in users bypass it — they've already seen the pitch and would rather
    land on the dashboard. Anonymous visitors get the marketing page with a
    Sign in call-to-action; the logout redirect also comes here so the
    just-signed-out user sees the front door rather than the login form.
    """
    if request.user.is_authenticated:
        return redirect("core:dashboard")
    modules = [
        "Products", "Categories", "Stock Ledger", "Customers",
        "Suppliers", "Bills", "Held Bills", "Cheques",
        "Cash Drawer", "Supplier Bills", "Customer Ledger", "Sales Report",
        "Production", "Daily Machine Run", "Petty Cash", "Material Purchasing",
        "Order Book", "Vehicle Tracker", "User Management", "Outstanding Report",
    ]
    return render(request, "landing.html", {"module_list": modules})


@require_POST
@login_required
def notification_dismiss(request):
    """Mark a single bell notification dismissed for the configured window.

    Expects a `key` in POST — the same stable key the notification carried
    when rendered. Fire-and-forget: the bell removes the card client-side
    before the request even completes, and this write only exists so the
    same alert doesn't come back on the next page load.
    """
    if request.POST.get("action") == "read_all":
        from .context_processors import notifications as visible_notifications
        from .notifications import mark_all_read
        mark_all_read(request.user, visible_notifications(request)["notifications"])
        return JsonResponse({"ok": True, "unread_count": 0})

    key = (request.POST.get("key") or "").strip()
    if key:
        dismiss_notification(request.session, key)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return JsonResponse({"ok": True})
    return redirect(request.META.get("HTTP_REFERER") or "core:dashboard")


def _cash_drawer_balance(queryset=None):
    """Net cash on hand: 'in' adds, 'out' and 'transfer' both remove.

    Takes a queryset so the same rule can price a slice of the log — the
    opening balance of a date range is this over everything before it.
    """
    if queryset is None:
        queryset = CashDrawer.objects.all()
    return queryset.aggregate(
        total=Coalesce(
            Sum(
                Case(
                    When(txn_type=CashDrawer.TxnType.IN, then=F("amount")),
                    When(txn_type__in=[CashDrawer.TxnType.OUT, CashDrawer.TxnType.TRANSFER], then=-F("amount")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )
            ),
            ZERO,
            output_field=MONEY,
        )
    )["total"]


@login_required
def dashboard(request):
    today = timezone.localdate()
    horizon = today + timedelta(days=CHEQUE_WARNING_DAYS)

    # Debtors carry a negative balance, so the sum is negative; flip it so the
    # card reads as a positive amount owed to the company.
    owed = Customer.objects.filter(balance__lt=0).aggregate(
        total=Coalesce(Sum("balance"), ZERO, output_field=MONEY)
    )["total"]
    total_outstanding = -owed

    todays_sales = (
        Bill.objects.filter(bill_date=today)
        .exclude(status=Bill.Status.CANCELLED)
        .aggregate(total=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY))["total"]
    )

    # Pending only: a held cheque is one we have chosen not to bank yet, and a
    # deposited one is finished with. No lower bound either — a cheque that
    # matured last week and still has not been banked is the most urgent row
    # on the page, not one to hide.
    maturing_cheques = (
        Cheque.objects.filter(maturity_date__lte=horizon, status=Cheque.Status.PENDING)
        .select_related("customer")
        .order_by("maturity_date")
    )

    recent_bills = Bill.objects.select_related("customer")[:5]

    # `owed` is the positive amount the customer owes, for display.
    top_customers = (
        Customer.objects.filter(balance__lt=0)
        .annotate(
            owed=ExpressionWrapper(Value(0) - F("balance"), output_field=MONEY)
        )
        .order_by("balance")[:5]
    )

    # Chart Data: Sales Trend (last 7 days)
    sales_labels = []
    sales_values = []
    bill_counts = []
    for i in range(6, -1, -1):
        d = today - timedelta(days=i)
        sales_labels.append(d.strftime("%a"))
        
        day_bills = Bill.objects.filter(bill_date=d).exclude(status=Bill.Status.CANCELLED)
        day_sales = day_bills.aggregate(total=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY))["total"]
        
        sales_values.append(float(day_sales))
        bill_counts.append(day_bills.count())

    # Chart Data: Payment Mix (last 30 days)
    thirty_days_ago = today - timedelta(days=30)
    payment_mix = (
        Bill.objects.filter(bill_date__gte=thirty_days_ago)
        .exclude(status=Bill.Status.CANCELLED)
        .values("payment_type")
        .annotate(total=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY))
        .order_by("-total")
    )
    payment_labels = []
    payment_values = []
    payment_type_map = dict(Bill.PaymentType.choices)

    for pm in payment_mix:
        if pm["total"] > 0:
            payment_labels.append(payment_type_map.get(pm["payment_type"], pm["payment_type"]))
            payment_values.append(float(pm["total"]))

    # ── Stock health ──────────────────────────────────────────────────────
    # Split rather than a single "needs attention" count so the operator can
    # see at a glance whether the shelf is genuinely bare or just running low.
    low_stock_qs = Product.objects.filter(
        is_active=True, qty__gt=0, qty__lte=settings.LOW_STOCK_THRESHOLD
    ).order_by("qty", "name")
    out_of_stock_qs = Product.objects.filter(is_active=True, qty__lte=0).order_by(
        "qty", "name"
    )
    low_stock_items = list(low_stock_qs[:6])
    low_stock_count = low_stock_qs.count()
    out_of_stock_count = out_of_stock_qs.count()

    # ── This month vs previous month ──────────────────────────────────────
    # Two figures the operator asks for weekly. Percent lives in the template
    # to keep the view thin, but the delta stays here because "did we grow"
    # is a business question not a display one.
    month_start = today.replace(day=1)
    if month_start.month == 1:
        prev_month_start = month_start.replace(year=month_start.year - 1, month=12)
    else:
        prev_month_start = month_start.replace(month=month_start.month - 1)

    def _sum_bills(start, end_exclusive):
        return (
            Bill.objects.filter(bill_date__gte=start, bill_date__lt=end_exclusive)
            .exclude(status=Bill.Status.CANCELLED)
            .aggregate(
                total=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY),
                count=Count("id"),
            )
        )

    this_month = _sum_bills(month_start, month_start + timedelta(days=32))
    prev_month = _sum_bills(prev_month_start, month_start)
    this_month_total = this_month["total"]
    prev_month_total = prev_month["total"]

    if prev_month_total > 0:
        month_delta_pct = float(
            (this_month_total - prev_month_total) / prev_month_total * 100
        )
    elif this_month_total > 0:
        month_delta_pct = 100.0
    else:
        month_delta_pct = 0.0

    # ── Top-selling products this month ──────────────────────────────────
    top_products = (
        BillItem.objects.filter(
            bill__bill_date__gte=month_start,
        )
        .exclude(bill__status=Bill.Status.CANCELLED)
        .values("product__name", "product__size")
        .annotate(
            qty_sold=Coalesce(Sum("qty"), ZERO, output_field=MONEY),
            revenue=Coalesce(Sum("line_total"), ZERO, output_field=MONEY),
        )
        .order_by("-revenue")[:5]
    )

    # A compact copy for the horizontal bar chart — full name plus revenue as
    # a plain float, so the template hands Chart.js numbers rather than
    # Decimals it would have to coerce.
    top_products_json = json.dumps(
        [
            {
                "label": f"{row['product__name']} {row['product__size']}".strip(),
                "value": float(row["revenue"]),
            }
            for row in top_products
        ]
    )

    # ── Revenue by month, last 6 months ──────────────────────────────────
    # Six cheap aggregates for the trend bar chart. Walking first-of-month to
    # first-of-month keeps each bucket a whole calendar month regardless of
    # length, which a rolling 30-day window could not.
    def _add_months(anchor, delta):
        """First-of-month `delta` months from `anchor` (delta may be negative)."""
        month_index = anchor.year * 12 + (anchor.month - 1) + delta
        return date(month_index // 12, month_index % 12 + 1, 1)

    monthly_labels = []
    monthly_values = []
    for back in range(5, -1, -1):
        m_start = _add_months(month_start, -back)
        m_end = _add_months(month_start, -back + 1)
        m_total = (
            Bill.objects.filter(bill_date__gte=m_start, bill_date__lt=m_end)
            .exclude(status=Bill.Status.CANCELLED)
            .aggregate(total=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY))["total"]
        )
        monthly_labels.append(m_start.strftime("%b"))
        monthly_values.append(float(m_total))

    # ── Bill status mix (open receivables health) ────────────────────────
    # A doughnut of how the live bills sit — paid vs part vs unpaid — reads as
    # "how healthy is what's on the books" at a glance.
    status_rows = (
        Bill.objects.exclude(status=Bill.Status.CANCELLED)
        .values("status")
        .annotate(n=Count("id"))
    )
    status_map = {row["status"]: row["n"] for row in status_rows}
    status_display = dict(Bill.Status.choices)
    status_labels = []
    status_values = []
    for key in (Bill.Status.PAID, Bill.Status.PARTIAL, Bill.Status.UNPAID):
        if status_map.get(key):
            status_labels.append(status_display[key])
            status_values.append(status_map[key])

    return render(
        request,
        "core/dashboard.html",
        {
            "total_outstanding": total_outstanding,
            "todays_sales": todays_sales,
            "cash_balance": _cash_drawer_balance(),
            "maturing_cheques": maturing_cheques,
            "maturing_count": maturing_cheques.count(),
            # Identifies exactly this set of warnings on this day, so a dismissal
            # lasts until the warnings actually change rather than for ever.
            "cheque_signature": _warning_signature(today, maturing_cheques),
            "recent_bills": recent_bills,
            "top_customers": top_customers,
            "warning_days": CHEQUE_WARNING_DAYS,
            "today": today,
            "sales_labels_json": json.dumps(sales_labels),
            "sales_values_json": json.dumps(sales_values),
            "bill_counts_json": json.dumps(bill_counts),
            "payment_labels_json": json.dumps(payment_labels),
            "payment_values_json": json.dumps(payment_values),
            "low_stock_items": low_stock_items,
            "low_stock_count": low_stock_count,
            "out_of_stock_count": out_of_stock_count,
            "low_stock_threshold": settings.LOW_STOCK_THRESHOLD,
            "this_month_total": this_month_total,
            "this_month_count": this_month["count"],
            "prev_month_total": prev_month_total,
            "month_delta_pct": month_delta_pct,
            "month_label": month_start.strftime("%B %Y"),
            "top_products": top_products,
            "top_products_json": top_products_json,
            "monthly_labels_json": json.dumps(monthly_labels),
            "monthly_values_json": json.dumps(monthly_values),
            "status_labels_json": json.dumps(status_labels),
            "status_values_json": json.dumps(status_values),
        },
    )


# --------------------------------------------------------------------- users
# Super-admin only. There is no self-registration: every account is created
# here, and its first password is generated rather than chosen.

#: Where a generated password waits between the POST that made it and the page
#: that shows it. The session, not a message, because it is popped exactly once
#: and must not survive into a second render.
CREDENTIALS_KEY = "new_credentials"


def _stash_credentials(request, username, password):
    request.session[CREDENTIALS_KEY] = {"username": username, "password": password}


def _pop_credentials(request):
    """The generated password, once.

    pop rather than read: refreshing the list, or coming back to it later, must
    not put the password back on screen. Once it has been rendered it is gone —
    the stored hash is all that is left, and a lost password is reset, not
    recovered.
    """
    return request.session.pop(CREDENTIALS_KEY, None)


@super_admin_required
def user_list(request):
    users = User.objects.order_by("username")
    page_obj = _paginate(request, users)
    return render(
        request,
        "core/user_list.html",
        {
            "page_obj": page_obj,
            "users": page_obj.object_list,
            "credentials": _pop_credentials(request),
        },
    )


@super_admin_required
def manager_permissions(request, user_pk=None):
    managers = User.objects.filter(role=User.Role.MANAGER, is_active=True).order_by("username")
    selected = get_object_or_404(managers, pk=user_pk) if user_pk else managers.first()
    definitions = PermissionDefinition.objects.filter(is_active=True, codename__in=ASSIGNABLE_CODES)
    if selected and request.method == "POST":
        requested = set(request.POST.getlist("permissions"))
        valid = set(definitions.values_list("codename", flat=True))
        requested = with_required_views(requested & valid)
        with transaction.atomic():
            User.objects.select_for_update().get(pk=selected.pk)
            existing = set(
                PermissionAssignment.objects.filter(user=selected).values_list(
                    "permission__codename", flat=True
                )
            )
            PermissionAssignment.objects.filter(user=selected).exclude(
                permission__codename__in=requested
            ).delete()
            for definition in definitions.filter(codename__in=requested):
                if definition.codename not in existing:
                    PermissionAssignment.objects.create(
                        user=selected, permission=definition, granted_by=request.user
                    )
                    PermissionAudit.objects.create(
                        actor=request.user, target_user=selected,
                        permission=definition, action=PermissionAudit.Action.GRANT,
                    )
            for codename in existing - requested:
                definition = PermissionDefinition.objects.get(codename=codename)
                PermissionAudit.objects.create(
                    actor=request.user, target_user=selected,
                    permission=definition, action=PermissionAudit.Action.REVOKE,
                )
        messages.success(request, f"Permissions updated for {selected.username}.")
        return redirect("core:manager_permissions_for_user", user_pk=selected.pk)
    assigned = set(
        PermissionAssignment.objects.filter(user=selected).values_list(
            "permission__codename", flat=True
        )
    ) if selected else set()
    assigned = {code for code in ASSIGNABLE_CODES if assigned.intersection(permission_candidates(code))}
    grouped = {}
    for definition in definitions:
        grouped.setdefault(definition.module, []).append(definition)
    return render(request, "core/manager_permissions.html", {
        "managers": managers, "selected": selected, "permission_groups": grouped.items(),
        "assigned": assigned, "permission_audits": PermissionAudit.objects.filter(
            target_user=selected
        ).select_related("actor", "permission")[:30] if selected else [],
    })


@super_admin_required
def permission_templates(request):
    templates = PermissionTemplate.objects.prefetch_related("permissions").order_by("name")
    if request.method == "POST":
        name = request.POST.get("name", "").strip()
        if not name:
            messages.error(request, "Template name is required.")
        elif PermissionTemplate.objects.filter(name=name).exists():
            messages.error(request, "A template with that name already exists.")
        else:
            template = PermissionTemplate.objects.create(
                name=name, description=request.POST.get("description", ""),
                created_by=request.user,
            )
            selected = PermissionDefinition.objects.filter(
                codename__in=with_required_views(set(request.POST.getlist("permissions")) & ASSIGNABLE_CODES), is_active=True
            )
            template.permissions.set(selected)
            messages.success(request, f"Template '{name}' created.")
            return redirect("core:permission_templates")
    return render(request, "core/permission_templates.html", {
        "templates": templates,
        "permission_definitions": PermissionDefinition.objects.filter(is_active=True, codename__in=ASSIGNABLE_CODES),
        "managers": User.objects.filter(role=User.Role.MANAGER, is_active=True),
    })


@require_POST
@super_admin_required
def permission_template_assign(request, template_pk):
    template = get_object_or_404(PermissionTemplate, pk=template_pk)
    target = get_object_or_404(User, pk=request.POST.get("manager"), role=User.Role.MANAGER, is_active=True)
    with transaction.atomic():
        User.objects.select_for_update().get(pk=target.pk)
        codes = with_required_views(set(template.permissions.values_list("codename", flat=True)) & ASSIGNABLE_CODES)
        for definition in PermissionDefinition.objects.filter(is_active=True, codename__in=codes):
            assignment, created = PermissionAssignment.objects.get_or_create(
                user=target, permission=definition,
                defaults={"granted_by": request.user},
            )
            if created:
                PermissionAudit.objects.create(
                    actor=request.user, target_user=target, permission=definition,
                    template=template, action=PermissionAudit.Action.TEMPLATE_ASSIGN,
                )
        PermissionAudit.objects.create(
            actor=request.user, target_user=target, template=template,
            action=PermissionAudit.Action.TEMPLATE_ASSIGN,
            details="Copied template permissions without revoking existing grants.",
        )
    messages.success(request, f"Template copied to {target.username}.")
    return redirect("core:permission_templates")


@super_admin_required
def user_create(request):
    form = UserCreateForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        password = generate_password()
        user = form.save(commit=False)
        # set_password hashes it. The plain text exists only in this request,
        # long enough to be shown once.
        user.set_password(password)
        user.save()

        _stash_credentials(request, user.username, password)
        messages.success(request, f"{user.username} was created.")
        return redirect("core:user_list")

    return render(request, "core/user_form.html", {"form": form, "target": None})


@super_admin_required
def user_edit(request, pk):
    target = get_object_or_404(User, pk=pk)
    # A super admin editing themselves gets a reduced form: no role, no active
    # switch. See UserEditForm — the fields are dropped, not just hidden.
    is_self = target.pk == request.user.pk

    form = UserEditForm(request.POST or None, instance=target, is_self=is_self)
    if request.method == "POST" and form.is_valid():
        form.save()
        messages.success(request, f"{target.username} was updated.")
        return redirect("core:user_list")

    return render(
        request,
        "core/user_form.html",
        {"form": form, "target": target, "is_self": is_self},
    )


@super_admin_required
def user_set_password(request, pk):
    """A super admin types a new password for any user.

    Replaces the older reset-to-random flow: the operator picks the
    password themselves and hands it over directly, no on-screen dance
    with a generated string to write down. Own account still allowed —
    the session auth hash is re-stamped so the admin isn't kicked out
    of their own session mid-change.
    """
    target = get_object_or_404(User, pk=pk)
    form = SetUserPasswordForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        password = form.cleaned_data["new_password1"]
        target.set_password(password)
        target.save(update_fields=["password"])

        if target.pk == request.user.pk:
            update_session_auth_hash(request, target)

        messages.success(
            request,
            f"{target.username}'s password was updated.",
        )
        return redirect("core:user_list")

    return render(
        request,
        "core/user_set_password.html",
        {"form": form, "target": target},
    )


@login_required
def profile(request):
    """A user's own profile page — view details and change their password.

    Reachable by any signed-in user from the sidebar footer chip. Two forms
    on one page: basic details (name + email, username stays put) and
    password (current + new + confirm). Each has its own submit so the
    operator can change one without touching the other.
    """
    user = request.user
    details_form = ProfileDetailsForm(instance=user)
    password_form = ProfilePasswordForm(user=user)

    if request.method == "POST":
        action = request.POST.get("action") or ""
        if action == "details":
            details_form = ProfileDetailsForm(request.POST, instance=user)
            if details_form.is_valid():
                details_form.save()
                messages.success(request, "Profile updated.")
                return redirect("core:profile")
            messages.error(request, f"Profile not saved: {details_form.first_error()}")
        elif action == "password":
            password_form = ProfilePasswordForm(request.POST, user=user)
            if password_form.is_valid():
                user.set_password(password_form.cleaned_data["new_password1"])
                user.save(update_fields=["password"])
                # Re-stamp the session auth hash so this request doesn't
                # sign the user straight out.
                update_session_auth_hash(request, user)
                messages.success(request, "Password changed.")
                return redirect("core:profile")
            messages.error(request, f"Password not saved: {password_form.first_error()}")

    return render(
        request,
        "core/profile.html",
        {
            "details_form": details_form,
            "password_form": password_form,
        },
    )


@require_POST
@super_admin_required
def user_deactivate(request, pk):
    target = get_object_or_404(User, pk=pk)

    # Also the reason no "last super admin" check is needed: the only person
    # who can deactivate accounts is a super admin, and they cannot be the one
    # going inactive — so an active super admin always remains.
    if target.pk == request.user.pk:
        messages.error(request, "You can't deactivate your own account.")
        return redirect("core:user_list")

    target.is_active = False
    target.save(update_fields=["is_active"])
    messages.success(
        request,
        f"{target.username} was deactivated and can no longer sign in. "
        f"The records they created are unchanged.",
    )
    return redirect("core:user_list")


@require_POST
@super_admin_required
def user_activate(request, pk):
    target = get_object_or_404(User, pk=pk)
    target.is_active = True
    target.save(update_fields=["is_active"])
    messages.success(request, f"{target.username} can sign in again.")
    return redirect("core:user_list")


@require_POST
@super_admin_required
def user_delete(request, pk):
    """Hard-delete a user account.

    Refuses self-delete for the same reason `user_deactivate` does — the only
    people who can run this are super admins, and losing the last one would
    lock the app.

    User is `on_delete=PROTECT`-referenced from most audit trails (bill edits,
    settlements, adjustments, material purchases, weigh entries, etc.), so any
    account that has ever done anything cannot be hard-deleted. That's the
    point: the audit trail must stay whole. Catch the ProtectedError and steer
    the operator to Deactivate instead, matching the delete pattern used for
    Product/Category/Customer.
    """
    target = get_object_or_404(User, pk=pk)

    if target.pk == request.user.pk:
        messages.error(request, "You can't delete your own account.")
        return redirect("core:user_list")

    username = target.username
    try:
        target.delete()
    except ProtectedError:
        messages.error(
            request,
            f"{username} has records attached (bills, payments, audits) and "
            f"can't be deleted. Deactivate the account instead — it stops "
            f"them signing in without losing the history.",
        )
        return redirect("core:user_list")

    messages.success(request, f"{username} was deleted.")
    return redirect("core:user_list")


# --------------------------------------------------------------- audit log
# Super-admin only. Reads every business write across the system, filterable
# by month/user/action/target-type, with a "delete this whole month" button.


#: Rows per page on the log — the log is scanned in bulk (unlike the ledger),
#: so a shorter page pays off in scroll speed.
AUDIT_PAGE_SIZE = 40


def _audit_month_choices():
    """Distinct months present in the log, newest first.

    Powers both the month dropdown and the "delete this month" button list.
    Read as a list here rather than a queryset because the template iterates
    twice — once for the filter, once for the delete panel — and repeating
    the query would waste a round-trip for no gain.
    """
    months = (
        AuditLog.objects.values_list("month", flat=True)
        .distinct()
        .order_by("-month")
    )
    return list(months)


@super_admin_required
def audit_log_list(request):
    """The activity feed for the whole system.

    Filters read off the query string so a bookmark round-trips:
      ?month=YYYY-MM  (or ?month=all)
      ?user=<id>
      ?action=create|update|delete
      ?target=<ModelName>
      ?q=<free text against target_label/summary>
    """
    logs = AuditLog.objects.select_related("user").all()

    month_filter = get_month_filter(request)
    logs = month_filter.apply(logs, field="month")

    user_id = (request.GET.get("user") or "").strip()
    if user_id.isdigit():
        logs = logs.filter(user_id=int(user_id))

    action = (request.GET.get("action") or "").strip()
    if action in {choice for choice, _ in AuditLog.Action.choices}:
        logs = logs.filter(action=action)

    target = (request.GET.get("target") or "").strip()
    if target:
        logs = logs.filter(target_type=target)

    query = (request.GET.get("q") or "").strip()
    if query:
        logs = logs.filter(
            Q(target_label__icontains=query)
            | Q(summary__icontains=query)
            | Q(username_snapshot__icontains=query)
        )

    page_obj = _paginate(request, logs, per_page=AUDIT_PAGE_SIZE)

    # Cardinality summaries. Cheap enough — a month's log is tens of thousands
    # of rows at most in this project's scale.
    scoped = month_filter.apply(AuditLog.objects.all(), field="month")
    action_counts = (
        scoped.values("action")
        .annotate(n=Count("id"))
        .order_by("-n")
    )
    action_totals = {row["action"]: row["n"] for row in action_counts}

    return render(
        request,
        "core/audit_log.html",
        {
            "page_obj": page_obj,
            "logs": page_obj.object_list,
            "month_filter": month_filter,
            "month_choices": _audit_month_choices(),
            "user_choices": User.objects.order_by("username"),
            "target_choices": list(
                AuditLog.objects.values_list("target_type", flat=True)
                .distinct()
                .order_by("target_type")
            ),
            "action_choices": AuditLog.Action.choices,
            "action_totals": action_totals,
            "total_all_time": AuditLog.objects.count(),
            "total_in_scope": scoped.count(),
            "filters": {
                "user": user_id,
                "action": action,
                "target": target,
                "q": query,
            },
        },
    )


@require_POST
@super_admin_required
def audit_log_delete_month(request):
    """Delete every log row for the given month.

    Confirmed via a modal in the template. Reads `month=YYYY-MM` from POST;
    anything else — including the "all months" sentinel from the filter — is
    refused. Deleting the whole log unconditionally is a separate button
    below, deliberately kept apart from the routine month-purge to force a
    second confirmation.
    """
    from datetime import date as _date
    raw = (request.POST.get("month") or "").strip()
    try:
        year, month = raw.split("-")
        month_start = _date(int(year), int(month), 1)
    except (ValueError, TypeError):
        messages.error(request, "Pick a specific month to delete.")
        return redirect("core:audit_log_list")

    deleted, _ = AuditLog.objects.filter(month=month_start).delete()
    messages.success(
        request,
        f"Deleted {deleted} log entr{'y' if deleted == 1 else 'ies'} for "
        f"{month_start.strftime('%B %Y')}.",
    )
    return redirect("core:audit_log_list")


# ----------------------------------------------------------- billing settings
# Super-admin only. Singleton row edited in place — no create/list/delete.


@task_permission_required
def billing_settings(request):
    """Edit the company header/footer printed on every bill.

    Singleton — no pk in the URL. The model's `load()` returns the same row
    every time, so a fresh POST just re-saves it; nothing here has to worry
    about "which record" the operator is editing.
    """
    instance = BillingSettings.load()

    if request.method == "POST":
        form = BillingSettingsForm(request.POST, instance=instance)
        if form.is_valid():
            form.save()
            messages.success(request, "Billing settings updated.")
            return redirect("core:billing_settings")
        messages.error(request, "Please fix the highlighted fields.")
    else:
        form = BillingSettingsForm(instance=instance)

    # A sample bill id lets the "Preview" button open a real bill styled with
    # the current settings — no seed data, no pk in the URL is fine but the
    # template needs one.
    sample_bill_id = Bill.objects.order_by("-id").values_list("id", flat=True).first()

    return render(
        request,
        "core/billing_settings.html",
        {"form": form, "settings": instance, "sample_bill_id": sample_bill_id},
    )


# ---------------------------------------------------------------- categories
# Super-admin only. Managers are redirected to the dashboard with an error.


@task_permission_required
def category_list(request):
    query = request.GET.get("q", "").strip()

    # order_by repeats Category.Meta.ordering, which the annotate() below would
    # otherwise drop — see _bills_with_counts.
    categories = Category.objects.annotate(product_count=Count("products")).order_by(
        "name"
    )
    if query:
        categories = categories.filter(
            Q(name__icontains=query) | Q(description__icontains=query)
        )

    page_obj = _paginate(request, categories)

    return render(
        request,
        "core/category_list.html",
        {
            "page_obj": page_obj,
            "categories": page_obj.object_list,
            "query": query,
        },
    )


@task_permission_required
def category_create(request):
    form = CategoryForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        category = form.save()
        messages.success(request, f"Category '{category.name}' was created.")
        return redirect("core:category_list")

    return render(
        request,
        "core/category_form.html",
        {"form": form, "is_edit": False},
    )


@task_permission_required
def category_update(request, pk):
    category = get_object_or_404(Category, pk=pk)
    form = CategoryForm(request.POST or None, instance=category)

    if request.method == "POST" and form.is_valid():
        category = form.save()
        messages.success(request, f"Category '{category.name}' was updated.")
        return redirect("core:category_list")

    return render(
        request,
        "core/category_form.html",
        {"form": form, "category": category, "is_edit": True},
    )


@require_POST
@task_permission_required
def category_delete(request, pk):
    category = get_object_or_404(Category, pk=pk)
    name = category.name

    try:
        category.delete()
    except ProtectedError:
        # Product.category is on_delete=PROTECT, so a category still holding
        # products cannot be removed. Explain rather than 500.
        count = category.products.count()
        messages.error(
            request,
            f"Cannot delete '{name}' — {count} product{'' if count == 1 else 's'} "
            f"still belong to it. Reassign or remove them first.",
        )
    else:
        messages.success(request, f"Category '{name}' was deleted.")

    return redirect("core:category_list")


# ------------------------------------------------------------------ products
# Managers may list, create and edit. Deleting is super-admin only.


@login_required
def product_list(request):
    query = request.GET.get("q", "").strip()
    category_id = request.GET.get("category", "").strip()
    # ?view=stock — the sidebar's Stock Ledgers link — narrows the list to
    # products the operator would want to open a ledger for: negative
    # (oversold), zero, or low. ?stock= then splits that further:
    #   all  (default) — everything at or below the low threshold
    #   low  — only the low band (still on the shelf, but running down)
    #   out  — only empty or oversold (qty <= 0)
    stock_view = request.GET.get("view", "").strip() == "stock"
    stock_filter = request.GET.get("stock", "all").strip().lower()
    if stock_filter not in {"all", "low", "out"}:
        stock_filter = "all"

    # order_by repeats Product.Meta.ordering, which the annotate() below would
    # otherwise drop — see _bills_with_counts.
    products = (
        Product.objects.select_related("category")
        .annotate(custom_price_count=Count("customer_prices"))
        .order_by("name", "size")
    )
    if query:
        products = products.filter(name__icontains=query)

    # An unparsable ?category= is ignored rather than 500ing on a bad filter.
    selected_category = None
    if category_id.isdigit():
        selected_category = int(category_id)
        products = products.filter(category_id=selected_category)

    if stock_view:
        if stock_filter == "low":
            # On the shelf but at or below the threshold — reorder soon.
            products = products.filter(
                qty__gt=0, qty__lte=settings.LOW_STOCK_THRESHOLD
            )
        elif stock_filter == "out":
            # Empty (0) or oversold (negative).
            products = products.filter(qty__lte=0)
        else:
            products = products.filter(qty__lte=settings.LOW_STOCK_THRESHOLD)

    page_obj = _paginate(request, products)

    # Counts for the filter tabs, computed over the whole active catalogue so
    # each tab shows how many it holds regardless of which is selected.
    low_stock_total = Product.objects.filter(
        qty__gt=0, qty__lte=settings.LOW_STOCK_THRESHOLD
    ).count()
    out_stock_total = Product.objects.filter(qty__lte=0).count()

    # For the native <datalist> autocomplete on the search box. Flat list
    # of names; the browser filters as the operator types and Enter submits
    # the form as normal.
    suggest_names = list(
        Product.objects.order_by("name")
        .values_list("name", flat=True)
        .distinct()
    )

    return render(
        request,
        "core/product_list.html",
        {
            "page_obj": page_obj,
            "products": page_obj.object_list,
            "categories": Category.objects.all(),
            "query": query,
            "selected_category": selected_category,
            "stock_view": stock_view,
            "stock_filter": stock_filter,
            "low_stock_total": low_stock_total,
            "out_stock_total": out_stock_total,
            "is_filtered": bool(query or selected_category or stock_view),
            "low_stock_threshold": settings.LOW_STOCK_THRESHOLD,
            "suggest_names": suggest_names,
        },
    )


@login_required
def product_create(request):
    form = ProductForm(request.POST or None)

    if request.method == "POST" and form.is_valid():
        if not request.user.has_erp_permission("pricing.create"):
            form.add_error("default_price", "You do not have permission to create pricing.")
        else:
            product = form.save()
            messages.success(request, f"Product '{product}' was created.")
            return redirect("core:product_list")

    return render(
        request,
        "core/product_form.html",
        {"form": form, "is_edit": False},
    )


@login_required
def product_update(request, pk):
    product = get_object_or_404(Product, pk=pk)
    form = ProductForm(request.POST or None, instance=product)

    if request.method == "POST" and form.is_valid():
        if "default_price" in form.changed_data and not request.user.has_erp_permission(
            "pricing.edit"
        ):
            form.add_error("default_price", "You do not have permission to edit prices.")
        else:
            product = form.save()
            messages.success(request, f"Product '{product}' was updated.")
            return redirect("core:product_list")

    return render(
        request,
        "core/product_form.html",
        {"form": form, "product": product, "is_edit": True},
    )


@require_POST
@task_permission_required
def product_delete(request, pk):
    product = get_object_or_404(Product, pk=pk)
    label = str(product)

    try:
        product.delete()
    except ProtectedError:
        # Bill items, supplier bill items and production entries all PROTECT
        # their product, so anything with history stays put.
        messages.error(
            request,
            f"Cannot delete '{label}' — it is used by bills, supplier bills or "
            f"production entries. Deactivate it instead to hide it from new bills.",
        )
    else:
        messages.success(request, f"Product '{label}' was deleted.")

    return redirect("core:product_list")


@require_POST
@login_required
def product_toggle_active(request, pk):
    """Flip is_active from the list page. Answers JSON for the inline toggle."""
    product = get_object_or_404(Product, pk=pk)
    product.is_active = not product.is_active
    product.save(update_fields=["is_active"])

    return JsonResponse(
        {
            "ok": True,
            "is_active": product.is_active,
            "label": "Active" if product.is_active else "Inactive",
        }
    )


@login_required
def product_export_excel(request):
    """Download every product with its current stock as an .xlsx.

    Honours the same filters as product_list — ?q=, ?category=, ?view=stock
    and ?status=active|inactive — so the user can narrow the sheet first and
    then export exactly what they see.
    """
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    query = request.GET.get("q", "").strip()
    category_id = request.GET.get("category", "").strip()
    stock_view = request.GET.get("view", "").strip() == "stock"
    status = request.GET.get("status", "").strip().lower()

    products = (
        Product.objects.select_related("category")
        .annotate(custom_price_count=Count("customer_prices"))
        .order_by("name", "size")
    )
    if query:
        products = products.filter(name__icontains=query)
    if category_id.isdigit():
        products = products.filter(category_id=int(category_id))
    if stock_view:
        products = products.filter(qty__lte=settings.LOW_STOCK_THRESHOLD)
    if status == "active":
        products = products.filter(is_active=True)
    elif status == "inactive":
        products = products.filter(is_active=False)

    today = timezone.localdate()
    threshold = settings.LOW_STOCK_THRESHOLD

    wb = Workbook()
    ws = wb.active
    ws.title = "Stock"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    right = Alignment(horizontal="right")
    center = Alignment(horizontal="center")

    # Masthead
    ws["A1"] = "Senovka Plastics — Product Stock Report"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:H1")

    ws["A2"] = "As of"
    ws["A2"].font = Font(bold=True)
    ws["B2"] = today.strftime("%d %b %Y")

    # A short "filters used" line, so the exported file is self-documenting.
    filter_bits = []
    if query:
        filter_bits.append(f'Search: "{query}"')
    if category_id.isdigit():
        cat = Category.objects.filter(pk=int(category_id)).first()
        if cat:
            filter_bits.append(f"Category: {cat.name}")
    if stock_view:
        filter_bits.append(f"Low stock only (≤ {threshold})")
    if status in ("active", "inactive"):
        filter_bits.append(f"Status: {status.title()}")
    if filter_bits:
        ws["C2"] = "Filters"
        ws["C2"].font = Font(bold=True)
        ws["D2"] = " · ".join(filter_bits)
        ws.merge_cells("D2:H2")

    # Items header
    HEADERS = [
        "No", "Name", "Size", "Category",
        "Qty", "Stock Status", "Default Price", "Active",
    ]
    header_row = 4
    for idx, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center

    def stock_status(qty):
        if qty < 0:
            return "Oversold"
        if qty == 0:
            return "Out of Stock"
        if qty <= threshold:
            return "Low Stock"
        return "In Stock"

    row_num = header_row + 1
    for i, product in enumerate(products, start=1):
        ws.cell(row=row_num, column=1, value=i).alignment = center
        ws.cell(row=row_num, column=2, value=product.name)
        ws.cell(row=row_num, column=3, value=product.size or "")
        ws.cell(row=row_num, column=4, value=product.category.name)

        c_qty = ws.cell(row=row_num, column=5, value=float(product.qty))
        c_qty.alignment = right
        c_qty.number_format = "#,##0.000"

        ws.cell(row=row_num, column=6, value=stock_status(product.qty)).alignment = center

        c_price = ws.cell(row=row_num, column=7, value=float(product.default_price))
        c_price.alignment = right
        c_price.number_format = "#,##0.00"

        ws.cell(
            row=row_num, column=8,
            value="Yes" if product.is_active else "No",
        ).alignment = center
        row_num += 1

    # Freeze the masthead + header row so the header stays visible on scroll.
    ws.freeze_panes = f"A{header_row + 1}"

    # Column widths — a rough auto-size based on typical content width.
    widths = {"A": 5, "B": 32, "C": 12, "D": 18, "E": 12, "F": 14, "G": 14, "H": 9}
    for letter, width in widths.items():
        ws.column_dimensions[letter].width = width

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="products_stock_{today.strftime("%Y-%m-%d")}.xlsx"'
    )
    return response


def _stock_events(product):
    """Every stock movement on `product` as event dicts, sorted oldest-first.

    Shared by `_stock_ledger_rows` (which turns them into display rows) and
    `_recompute_stock` (which walks them to reset adjustment deltas and the
    shelf figure). Keeping one builder means the two can never disagree on the
    order events happened in — and the order is what decides the balance an
    adjustment sees on its date.

    Four sources land in one column layout:
      Production       — a ProductionEntry (own manufacture / oversale cover)
      Supplier receipt — a SupplierBillItem (goods arriving from a supplier)
      Sale             — a BillItem (goods leaving on a customer bill)
      Adjustment       — a StockAdjustment (a manual "set the shelf to X")
    """
    events = []

    # Oversale ProductionEntry rows only store the *bill's database id* in
    # their reason text (e.g. "Oversale — Bill #272") — never the
    # bill.bill_number operators actually search the bill list by, and the two
    # drift apart over time (drafts, cancellations, deletions). Resolve every
    # referenced bill once, up front, so the ledger can show and link the
    # real bill_number instead of the internal id. Reading `bill.pk` back out
    # of the reason text is intentional and must track how it's written in
    # _write_bill/_reverse_bill (OVERSALE_REASON_PREFIX + f" Bill #{bill.pk}");
    # the stored text itself is never rewritten here.
    oversale_bill_pks = set()
    for reason in (
        ProductionEntry.objects.filter(
            product=product, reason__startswith=OVERSALE_REASON_PREFIX
        )
        .values_list("reason", flat=True)
    ):
        match = re.search(r"Bill #(\d+)$", reason)
        if match:
            oversale_bill_pks.add(int(match.group(1)))
    oversale_bills = {
        b.pk: b
        for b in Bill.objects.filter(pk__in=oversale_bill_pks).only("pk", "bill_number")
    }

    for entry in ProductionEntry.objects.filter(product=product):
        is_oversale = entry.reason.startswith(OVERSALE_REASON_PREFIX)
        customer = entry.reason or ""
        bill_number = ""
        bill_pk = None
        if is_oversale:
            match = re.search(r"Bill #(\d+)$", entry.reason)
            referenced_pk = int(match.group(1)) if match else None
            bill = oversale_bills.get(referenced_pk) if referenced_pk else None
            if bill and bill.bill_number:
                bill_number = f"#{bill.bill_number:04d}"
                bill_pk = bill.pk
                customer = f"Oversale — Bill {bill_number}"
            elif bill:
                # Exists but has no bill_number of its own (rare) — still link
                # straight to it rather than showing a dead-end number.
                bill_pk = bill.pk
                customer = f"Oversale — Bill #{bill.pk:04d}"
            else:
                # The bill this oversale cover was created for no longer
                # exists (deleted outside the normal edit/delete flow, which
                # would have removed this row too) — flag it instead of
                # silently showing a number nothing owns.
                customer = f"{entry.reason} (bill deleted)"
        events.append(
            {
                "date": entry.production_date,
                # (date, kind, tiebreaker) — production comes before same-day
                # sales so the sale reads as drawing on that morning's batch,
                # not on stock that arrived later in the day.
                # Third slot is a number in every bucket-0 key: a supplier
                # receipt has no timestamp, and a datetime next to a date in
                # the same slot makes the sort raise on a shared day.
                "_sort": (entry.production_date, 0, entry.created_at.timestamp(), entry.pk),
                "kind": "oversale" if is_oversale else "production",
                "production": entry.qty_produced,
                "sales": None,
                "customer": customer,
                "bill_number": bill_number,
                "bill_pk": bill_pk,
                "_created_at": entry.created_at,
            }
        )

    supplier_items = (
        SupplierBillItem.objects.filter(product=product)
        .exclude(supplier_bill__status=SupplierBill.Status.CANCELLED)
        .select_related("supplier_bill__supplier")
    )
    for item in supplier_items:
        sb = item.supplier_bill
        events.append(
            {
                "date": sb.bill_date,
                # No created_at on SupplierBillItem — order by pk within the
                # day, which is monotonic and stable across page loads.
                "_sort": (sb.bill_date, 0, 0.0, item.pk),
                "kind": "supplier",
                "production": item.qty,
                "sales": None,
                "customer": f"Supplier: {sb.supplier.name}",
                "bill_number": f"SUP-{sb.pk}",
                "_supplier_bill_pk": sb.pk,
            }
        )

    bill_items = (
        BillItem.objects.filter(product=product)
        .exclude(bill__status=Bill.Status.CANCELLED)
        .select_related("bill__customer")
    )

    # New-style oversale: how much of each bill's sale of this product went
    # past the shelf, for the "Oversold N" flag on its sale row. Purely a
    # display annotation — it does not change "sales" or the balance walk,
    # which already goes negative on its own from the sale's full qty.
    oversale_qty_by_bill = {}
    for rec in OversaleRecord.objects.filter(product=product):
        oversale_qty_by_bill[rec.bill_id] = (
            oversale_qty_by_bill.get(rec.bill_id, ZERO_QTY) + rec.qty
        )

    for item in bill_items:
        bill = item.bill
        if bill.is_walk_in:
            who = bill.walk_in_name or "Walk-in"
        elif bill.customer_id:
            who = bill.customer.name
        else:
            who = "—"
        events.append(
            {
                "date": bill.bill_date,
                # Sales sort *after* productions on the same day (kind=1 vs 0).
                "_sort": (bill.bill_date, 1, bill.bill_date, item.pk),
                "kind": "sale",
                "production": None,
                "sales": item.qty,
                "customer": who,
                # bill.bill_number is what operators actually search the bill
                # list by; bill.pk is only the internal id. Fall back to the
                # pk-based format for the rare bill saved before bill_number
                # was assigned, rather than showing a blank.
                "bill_number": (
                    f"#{bill.bill_number:04d}" if bill.bill_number else f"#{bill.pk:04d}"
                ),
                # Explicit pk so the template can link straight to the bill
                # without parsing the formatted "#0001" back apart.
                "bill_pk": bill.pk,
                "oversale_qty": oversale_qty_by_bill.get(bill.pk),
            }
        )

    # Customer returns put back on the shelf. Damaged lines never moved stock,
    # so they have no row here — the return's own page lists them. Bucket 2:
    # after the same day's sales, since goods come back after they went out.
    return_items = CustomerReturnItem.objects.filter(
        product=product, restocked=True
    ).select_related("customer_return__customer")
    for item in return_items:
        ret = item.customer_return
        events.append(
            {
                "date": ret.return_date,
                "_sort": (ret.return_date, 2, ret.created_at.timestamp(), item.pk),
                "kind": "return",
                "production": item.qty,
                "sales": None,
                "customer": f"Return — {ret.customer.name} ({item.reason_text})",
                "bill_number": ret.reference_no,
                "return_pk": ret.pk,
                "_created_at": ret.created_at,
            }
        )

    events.sort(key=lambda e: e["_sort"])

    # Manual stock corrections. An adjustment SETS the shelf to an exact figure
    # on its date; the delta it stores (`qty`) is what it took to get there
    # from the balance the ledger stood at *at that point* — recomputed by
    # `_recompute_stock`, never against the latest stock. Positive delta rides
    # in the PRODUCTION column, negative in the SALES column, and the
    # adjustment object is carried so the recompute can re-set it.
    adjustments = []
    for adj in (
        StockAdjustment.objects.filter(product=product)
        .select_related("adjusted_by")
        .order_by("created_at", "pk")
    ):
        is_up = adj.qty >= 0
        adjustments.append(
            {
                "date": adj.adjustment_date,
                "kind": "adjust_up" if is_up else "adjust_down",
                "production": adj.qty if is_up else None,
                "sales": (-adj.qty) if not is_up else None,
                "customer": f"Adjustment — {adj.reason} · by {adj.adjusted_by.username}",
                "bill_number": f"ADJ-{adj.pk}",
                "adjustment_pk": adj.pk,
                # The SET target and the object, for the recompute.
                "adjustment": adj,
                "target": adj.stock_after,
                # For the edit form in the ledger template.
                "adj_target": adj.stock_after,
                "adj_date": adj.adjustment_date,
                "adj_reason": adj.reason,
            }
        )

    return _place_adjustments(events, adjustments)


def _recorded_before(event, adj):
    """Was `event` already on the books when `adj`'s shelf count was taken?

    The count already reflects such a movement, so the adjustment must sit
    after it; anything recorded later happened to the counted shelf and sits
    after the adjustment. Without this, a count of 500 taken after the day's
    sales would be placed before them and the sales would be taken off the
    500 a second time.
    """
    if event.get("adjustment") is not None:
        return True  # already placed; same-day adjustments stay in save order
    if event.get("_created_at") is not None:
        return event["_created_at"] <= adj.created_at
    if event["kind"] == "supplier":
        if adj.last_supplier_bill_id is None:
            return True  # legacy: receipts sat before the adjustment
        return event["_supplier_bill_pk"] <= adj.last_supplier_bill_id
    # A sale.
    if adj.last_bill_id is None:
        return False  # legacy: the adjustment read as before the day's selling
    return (event.get("bill_pk") or 0) <= adj.last_bill_id


def _place_adjustments(events, adjustments):
    """Merge adjustments into the date-sorted `events`.

    Within its date, each adjustment goes after every movement recorded
    before it was saved and before every movement recorded after — so the
    row lands on exactly the figure counted and later movements draw on it.
    Other events keep their relative order.
    """
    if not adjustments:
        return events

    by_date = {}
    for adj_event in adjustments:
        by_date.setdefault(adj_event["date"], []).append(adj_event)

    placed = []
    i = 0
    dates = sorted({e["date"] for e in events} | set(by_date))
    for d in dates:
        day = []
        while i < len(events) and events[i]["date"] == d:
            day.append(events[i])
            i += 1
        for adj_event in by_date.get(d, []):
            adj = adj_event["adjustment"]
            before = [e for e in day if _recorded_before(e, adj)]
            after = [e for e in day if not _recorded_before(e, adj)]
            day = before + [adj_event] + after
        placed.extend(day)
    return placed


#: Quantity zero, three decimal places — the shelf is counted in thousandths.
ZERO_QTY = Decimal("0.000")


def _stock_opening(product):
    """The shelf's baseline before any recorded movement (pre-app stock).

    opening = current shelf − everything the ledger says came in + everything
    it says went out, adjustments included at their current stored delta. A
    fact about history that does not move, so it is the fixed starting point
    the recompute walks from. Computed from the CURRENT consistent state, so
    call it before mutating an adjustment, never after.
    """
    events = _stock_events(product)
    total_in = sum((e["production"] or ZERO_QTY for e in events), ZERO_QTY)
    total_out = sum((e["sales"] or ZERO_QTY for e in events), ZERO_QTY)
    return product.qty - total_in + total_out


def _recompute_stock(product, opening):
    """Walk the ledger from `opening`, resetting every adjustment to a SET.

    Production and sales apply as deltas; an adjustment SETS the running
    balance to its target (`stock_after`) on its date, and its stored delta is
    rewritten to exactly (target − balance-at-that-date) so the ledger row
    lands on the number the operator typed — whatever the balance was just
    above it, higher or lower. Product.qty becomes the closing balance, so the
    shelf reflects the adjustment plus everything that happened after it.

    `opening` is passed in (not re-derived) because a delete removes an
    adjustment whose delta is still baked into Product.qty; the caller captures
    the opening from the consistent pre-mutation state and hands it here.
    """
    events = _stock_events(product)
    balance = opening
    for e in events:
        adj = e.get("adjustment")
        if adj is not None:
            target = adj.stock_after
            new_delta = target - balance
            if adj.qty != new_delta or adj.stock_before != balance:
                adj.qty = new_delta
                adj.stock_before = balance
                adj.save(update_fields=["qty", "stock_before"])
            balance = target
        elif e["production"] is not None:
            balance += e["production"]
        else:
            balance -= e["sales"]

    if product.qty != balance:
        Product.objects.filter(pk=product.pk).update(qty=balance)
        product.qty = balance
    return balance


def _stock_ledger_rows(product):
    """Every stock movement on `product`, oldest first, with a running balance
    and running production total.

    An opening "as stock" row is always first, holding the balance the ledger
    has to start from so it ends at Product.qty. Computed rather than stored:
    opening = current stock − sum(inputs) + sum(outputs). If everything has
    been recorded through the app since day one, opening comes out as 0.

    All work happens in Python because the balance and total both depend on
    every earlier row — SQL cannot express that a page at a time.
    """
    events = _stock_events(product)

    total_in = sum(
        (e["production"] or Decimal("0.000") for e in events), Decimal("0.000")
    )
    total_out = sum(
        (e["sales"] or Decimal("0.000") for e in events), Decimal("0.000")
    )
    # Opening = current shelf, minus everything the ledger says came in, plus
    # everything it says went out. If every movement has been recorded, this
    # comes to zero (or whatever the shelf held before the app was in use).
    opening = product.qty - total_in + total_out

    rows = []
    opening_date = events[0]["date"] if events else timezone.localdate()
    rows.append(
        {
            "date": opening_date,
            "production": None,
            "total": None,
            "sales": None,
            "balance": opening,
            "customer": "as stock",
            "bill_number": "",
            "kind": "opening",
        }
    )

    balance = opening
    running_total = Decimal("0.000")
    for e in events:
        if e["production"] is not None:
            balance += e["production"]
            # A return is goods coming back, not goods made: it moves the
            # balance but stays out of the cumulative production counter.
            is_return = e["kind"] == "return"
            if not is_return:
                running_total += e["production"]
            rows.append(
                {
                    "date": e["date"],
                    "production": e["production"],
                    "total": None if is_return else running_total,
                    "return_pk": e.get("return_pk"),
                    "sales": None,
                    "balance": balance,
                    "customer": e["customer"],
                    "bill_number": e["bill_number"],
                    "kind": e["kind"],
                    "bill_pk": e.get("bill_pk"),
                    "adjustment_pk": e.get("adjustment_pk"),
                    # For the edit form: the target set, the date, the reason.
                    "adj_target": e.get("adj_target"),
                    "adj_date": e.get("adj_date"),
                    "adj_reason": e.get("adj_reason"),
                }
            )
        else:
            balance -= e["sales"]
            rows.append(
                {
                    "date": e["date"],
                    "production": None,
                    # TOTAL only advances on production/supplier rows — it is
                    # a cumulative production counter, not a running balance.
                    "total": None,
                    "sales": e["sales"],
                    "balance": balance,
                    "customer": e["customer"],
                    "bill_number": e["bill_number"],
                    "kind": e["kind"],
                    "bill_pk": e.get("bill_pk"),
                    "adjustment_pk": e.get("adjustment_pk"),
                    "adj_target": e.get("adj_target"),
                    "adj_date": e.get("adj_date"),
                    "adj_reason": e.get("adj_reason"),
                    # How much of this sale had no stock behind it — display
                    # only, never part of the balance/total math above.
                    "oversale_qty": e.get("oversale_qty"),
                }
            )

    return {
        "rows": rows,
        "opening": opening,
        "total_produced": total_in,
        "total_sold": total_out,
        "closing_balance": balance,
    }


def _ledger_period(request):
    """Resolve the ledger's display/stat window from the query string.

    Three shapes, in precedence order:
      • an explicit date range — ``?from_date=`` / ``?to_date=`` (either bound
        optional, so "from March onward" or "up to June" both work);
      • a single month — ``?month=YYYY-MM`` (the default is the current month);
      • all time — ``?month=all``.

    `start` / `end` may each be None, meaning unbounded on that side. Also
    returns a heading `label`, a `mode` string, a `token` for filenames, and
    the raw `MonthFilter` so the month picker still round-trips.
    """
    month_filter = get_month_filter(request)
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    # A range beats the month picker the moment either bound is supplied.
    if from_date or to_date:
        start, end = from_date, to_date
        if start and end and start > end:
            start, end = end, start  # tolerate reversed inputs
        if start and end:
            label = f"{start:%d %b %Y} – {end:%d %b %Y}"
            token = f"{start:%Y-%m-%d}_to_{end:%Y-%m-%d}"
        elif start:
            label = f"From {start:%d %b %Y}"
            token = f"from_{start:%Y-%m-%d}"
        else:
            label = f"Up to {end:%d %b %Y}"
            token = f"upto_{end:%Y-%m-%d}"
        return {
            "start": start, "end": end, "label": label, "mode": "range",
            "is_all_time": False, "month_filter": month_filter, "token": token,
            "from_date": start, "to_date": end,
        }

    if month_filter.is_all_time:
        return {
            "start": None, "end": None, "label": "All time", "mode": "all",
            "is_all_time": True, "month_filter": month_filter, "token": "all",
            "from_date": None, "to_date": None,
        }

    return {
        "start": month_filter.start, "end": month_filter.end,
        "label": month_filter.label, "mode": "month",
        "is_all_time": False, "month_filter": month_filter,
        "token": month_filter.param,
        "from_date": None, "to_date": None,
    }


def _ledger_period_slice(rows, start, end):
    """Rows within [start, end] plus period-scoped opening/produced/sold/closing.

    `rows` is the full ledger (its first entry is the synthetic opening row),
    each carrying a running balance already walked over the *whole* history.
    Either bound may be None for open-ended.

    The window's opening is the balance as it stood *just before* it — the last
    row dated before `start` — so a month's figures read as that month's own
    movement laid over the balance carried in from before it. Produced and sold
    sum only the rows inside the window; closing is the balance the last such
    row left behind (or the opening, when the window is empty). The invariant
    opening + produced − sold == closing holds because every row moves the
    balance by exactly +production or −sales.
    """
    prior_balance = None
    in_period = []
    for r in rows:
        d = r["date"]
        if start is not None and d < start:
            prior_balance = r["balance"]
            continue
        if end is not None and d > end:
            continue
        in_period.append(r)

    if prior_balance is not None:
        opening = prior_balance
    else:
        opening = rows[0]["balance"] if rows else ZERO_QTY

    produced = sum((r["production"] or ZERO_QTY for r in in_period), ZERO_QTY)
    sold = sum((r["sales"] or ZERO_QTY for r in in_period), ZERO_QTY)
    closing = in_period[-1]["balance"] if in_period else opening
    # Reporting only — oversale_qty never fed into `produced`/`sold`/`closing`
    # above, so this is purely "how much of that selling had no stock behind
    # it", not a component of the stock math.
    oversold = sum((r.get("oversale_qty") or ZERO_QTY for r in in_period), ZERO_QTY)

    return in_period, {
        "opening": opening,
        "total_produced": produced,
        "total_sold": sold,
        "total_oversold": oversold,
        "closing_balance": closing,
    }


@require_POST
@login_required
def stock_adjust_create(request, pk):
    """Set a product's shelf to an exact quantity on a chosen date.

    The form's `qty` field is the TARGET the operator wants the ledger to read
    on the adjustment's date — not a delta. `_recompute_stock` works out the
    delta needed to hit that target from the balance the ledger stood at on
    that date (which can be higher or lower than the target), rewrites the
    stored delta to match, and recomputes Product.qty as the new closing.
    Wrapped in one transaction so a mid-flight failure cannot leave the shelf
    half-moved.
    """
    product = get_object_or_404(Product, pk=pk)
    form = StockAdjustmentForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Adjustment not saved: {form.first_error()}")
        return redirect("core:stock_ledger", pk=product.pk)

    target = form.cleaned_data["qty"]  # desired stock on the adjustment date

    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=product.pk)
        # Capture the baseline while the shelf and the adjustments still agree.
        opening = _stock_opening(product)

        entry = form.save(commit=False)
        entry.product = product
        entry.adjusted_by = request.user
        entry.stock_after = target
        entry.stock_before = target        # placeholder; recompute fixes it
        entry.qty = ZERO_QTY               # placeholder; recompute fixes it
        # Everything on the books right now is already in the count.
        entry.last_bill_id = Bill.objects.aggregate(m=Max("pk"))["m"] or 0
        entry.last_supplier_bill_id = (
            SupplierBill.objects.aggregate(m=Max("pk"))["m"] or 0
        )
        entry.save()

        _recompute_stock(product, opening)
        entry.refresh_from_db()

    messages.success(
        request,
        f"Stock set to {target} on {entry.adjustment_date:%d %b %Y} for "
        f"{product.name}. "
        f"(Changed by {'+' if entry.qty >= 0 else ''}{entry.qty} on that date.)",
    )
    return redirect("core:stock_ledger", pk=product.pk)


@require_POST
@task_permission_required
def stock_adjust_edit(request, pk):
    """Change an existing adjustment's target, date or reason.

    Editing the target to 9,000 makes that date's row read exactly 9,000,
    whatever it read before, and re-flows every later movement (and any later
    adjustment) from there. Super-admin only, the same bar as delete: an
    adjustment is what a counted-shelf correction rests on.
    """
    entry = get_object_or_404(
        StockAdjustment.objects.select_related("product"), pk=pk
    )
    # Bind the form to the row but present the TARGET (stock_after) in the qty
    # field, not the stored delta — the operator edits the figure they want on
    # the shelf, exactly as when creating one.
    form = StockAdjustmentForm(request.POST, instance=entry)
    if not form.is_valid():
        messages.error(request, f"Adjustment not saved: {form.first_error()}")
        return redirect("core:stock_ledger", pk=entry.product_id)

    target = form.cleaned_data["qty"]

    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=entry.product_id)
        opening = _stock_opening(product)   # before mutating

        entry = form.save(commit=False)
        entry.stock_after = target          # new SET target
        # qty/stock_before are rewritten by the recompute.
        entry.save()

        _recompute_stock(product, opening)

    messages.success(
        request,
        f"Adjustment updated — stock set to {target} on "
        f"{entry.adjustment_date:%d %b %Y} for {product.name}.",
    )
    return redirect("core:stock_ledger", pk=product.pk)


@require_POST
@task_permission_required
def stock_adjust_delete(request, pk):
    """Remove an adjustment and re-flow the ledger without it.

    Super-admin only — an adjustment is what accountability rests on for
    counted-shelf and scrap corrections, so managers can create them but
    only a super admin can rewind one. Deleting one re-flows every later
    movement from the balance that stood before it.
    """
    entry = get_object_or_404(
        StockAdjustment.objects.select_related("product"), pk=pk
    )
    with transaction.atomic():
        product = Product.objects.select_for_update().get(pk=entry.product_id)
        # Baseline captured while the deleted row's delta is still in Product.qty
        # and in the events — so opening comes out as the true pre-app stock.
        opening = _stock_opening(product)
        entry.delete()
        _recompute_stock(product, opening)

    messages.success(request, f"Adjustment on {product.name} removed.")
    return redirect("core:stock_ledger", pk=product.pk)


@login_required
def stock_ledger(request, pk):
    """One product's full movement history with a running balance.

    The month filter narrows the *display* — the running balance is still
    computed over the whole ledger, so the first row shown carries the
    balance as it stood at the end of the prior month, not zero.
    """
    product = get_object_or_404(Product.objects.select_related("category"), pk=pk)

    ledger = _stock_ledger_rows(product)

    # The window (a month, a custom date range, or all time) scopes both the
    # rows shown *and* the opening/produced/sold/closing figures above them —
    # so the cards read "this month's movement", not the whole history's.
    period = _ledger_period(request)
    rows, stats = _ledger_period_slice(ledger["rows"], period["start"], period["end"])

    # Keep the running balances and period stats chronological, but present
    # the newest movement first for the operator scanning the ledger.
    page_obj = _paginate(request, list(reversed(rows)), settings.PAGINATE_BY_REPORTS)

    # If the ledger's all-time closing figure disagrees with the shelf, say so —
    # a mismatch means a stock move happened outside the app. This check is
    # deliberately period-independent: it is about the whole ledger vs reality.
    ledger_mismatch = ledger["closing_balance"] != product.qty

    return render(
        request,
        "core/stock_ledger.html",
        {
            "product": product,
            "page_obj": page_obj,
            "rows": page_obj.object_list,
            "month_filter": period["month_filter"],
            "period": period,
            "from_date": period["from_date"],
            "to_date": period["to_date"],
            "opening_balance": stats["opening"],
            "total_produced": stats["total_produced"],
            "total_sold": stats["total_sold"],
            "total_oversold": stats["total_oversold"],
            "closing_balance": stats["closing_balance"],
            "all_time_closing": ledger["closing_balance"],
            "current_stock": product.qty,
            "ledger_mismatch": ledger_mismatch,
            "low_stock_threshold": settings.LOW_STOCK_THRESHOLD,
        },
    )


def _write_stock_ledger_sheet(ws, product, period):
    """Write one product's whole ledger onto worksheet `ws`.

    Extracted so the single-product export and the multi-product bulk export
    can share every column width, colour and border rule — the two would drift
    the moment either one grew a column, and a stock ledger that prints
    differently in the bulk file from the direct download is exactly the sort
    of thing that quietly loses a reader's trust.

    `period` is the dict from `_ledger_period`: it scopes both the rows written
    and the opening/produced/sold/closing summary, so the sheet matches the
    on-screen figures for the same window.
    """
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    ledger = _stock_ledger_rows(product)
    rows, stats = _ledger_period_slice(
        ledger["rows"], period["start"], period["end"]
    )

    thin = Side(style="thin")
    border_all = Border(top=thin, bottom=thin, left=thin, right=thin)
    bold = Font(bold=True)
    bold_large = Font(bold=True, size=14)
    center = Alignment(horizontal="center", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    left = Alignment(horizontal="left", vertical="center")

    header_fill = PatternFill("solid", fgColor="1F2937")
    header_font = Font(bold=True, color="FFFFFF")

    fill_opening = PatternFill("solid", fgColor="F3F4F6")
    fill_production = PatternFill("solid", fgColor="ECFDF5")
    fill_supplier = PatternFill("solid", fgColor="F0F9FF")
    fill_sale = PatternFill("solid", fgColor="FFF1F2")
    fill_adjust = PatternFill("solid", fgColor="FEF3C7")

    ws.column_dimensions["A"].width = 15
    ws.column_dimensions["B"].width = 18
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 18
    ws.column_dimensions["E"].width = 16
    ws.column_dimensions["F"].width = 18
    ws.column_dimensions["G"].width = 30
    ws.column_dimensions["H"].width = 15

    ws["A1"] = "Senovka Plastics — Stock Ledger"
    ws["A1"].font = bold_large
    ws.merge_cells("A1:H1")

    ws["A2"] = "Product:"; ws["B2"] = product.name; ws["B2"].font = bold
    ws["C2"] = "Size:"; ws["D2"] = product.size or "—"; ws["D2"].font = bold
    ws["E2"] = "Category:"; ws["F2"] = product.category.name; ws["F2"].font = bold
    ws["G2"] = "Period:"; ws["H2"] = period["label"]; ws["H2"].font = bold

    for cell_addr in ["A2", "C2", "E2", "G2"]:
        ws[cell_addr].font = Font(bold=True)

    ws["A4"] = "Opening Balance"; ws["B4"] = float(stats["opening"])
    ws["C4"] = "Total Produced"; ws["D4"] = float(stats["total_produced"])
    ws["E4"] = "Total Sold"; ws["F4"] = float(stats["total_sold"])
    ws["G4"] = "Closing Balance"; ws["H4"] = float(stats["closing_balance"])

    ws["B4"].font = bold; ws["D4"].font = bold; ws["F4"].font = bold; ws["H4"].font = bold
    for cell_addr in ["A4", "C4", "E4", "G4"]:
        ws[cell_addr].font = Font(bold=True)

    headers = [
        "Date", "Type", "Production (+)", "Cumulative Prod.",
        "Sales (-)", "Running Balance", "Customer / Detail", "Ref / Bill No",
    ]
    header_row = 6
    for idx, name in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border_all

    row_num = header_row + 1
    for r in rows:
        kind = r["kind"]
        kind_label = kind.title().replace("_", " ")
        row_fill = None
        if kind == "opening":
            row_fill = fill_opening
        elif kind == "production" or kind == "oversale":
            row_fill = fill_production
        elif kind == "supplier":
            row_fill = fill_supplier
        elif kind == "sale":
            row_fill = fill_sale
        elif kind in ("adjust_up", "adjust_down"):
            row_fill = fill_adjust

        c_date = ws.cell(row=row_num, column=1, value=r["date"].strftime("%d %b %Y"))
        c_type = ws.cell(row=row_num, column=2, value=kind_label)
        c_prod = ws.cell(row=row_num, column=3, value=float(r["production"]) if r["production"] is not None else "")
        c_cum = ws.cell(row=row_num, column=4, value=float(r["total"]) if r["total"] is not None else "")
        c_sales = ws.cell(row=row_num, column=5, value=float(r["sales"]) if r["sales"] is not None else "")
        c_bal = ws.cell(row=row_num, column=6, value=float(r["balance"]))
        c_cust = ws.cell(row=row_num, column=7, value=r["customer"])
        c_ref = ws.cell(row=row_num, column=8, value=r["bill_number"])

        c_date.alignment = center
        c_type.alignment = center
        c_prod.alignment = right
        c_cum.alignment = right
        c_sales.alignment = right
        c_bal.alignment = right
        c_cust.alignment = left
        c_ref.alignment = center

        for cell in (c_prod, c_cum, c_sales, c_bal):
            cell.number_format = "#,##0.000"

        for c_idx in range(1, 9):
            cell = ws.cell(row=row_num, column=c_idx)
            cell.border = border_all
            if row_fill:
                cell.fill = row_fill
            if kind == "opening":
                cell.font = Font(italic=True)

        row_num += 1

    for c_idx in range(1, 9):
        ws.cell(row=row_num, column=c_idx).border = Border(top=thin)


def _sheet_title_for(base, used_titles):
    """A safe, unique worksheet title.

    Excel caps sheet names at 31 characters and rejects `[ ] : * ? / \\`. Two
    selected products with the same first 31 chars would also collide, so we
    disambiguate with a numeric suffix. The `used_titles` set is mutated in
    place — passing it back to the caller means the next sheet reuses the same
    memory of what's already claimed.
    """
    cleaned = "".join(c for c in base if c not in "[]:*?/\\")[:31].strip() or "Sheet"
    candidate = cleaned
    suffix = 2
    while candidate in used_titles:
        # Reserve room for the suffix so the trimmed version still fits.
        room = 31 - len(f" ({suffix})")
        candidate = f"{cleaned[:room]} ({suffix})"
        suffix += 1
    used_titles.add(candidate)
    return candidate


def _xlsx_response(wb, filename):
    """Serialise a workbook to a Content-Disposition HTTP response."""
    from io import BytesIO

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


@login_required
def stock_ledger_excel(request, pk):
    """One product's full movement history as an Excel sheet.

    Respects the active month filter. Delegates the sheet body to
    `_write_stock_ledger_sheet` — the bulk export uses the same helper so the
    two exports never render differently.
    """
    from openpyxl import Workbook

    product = get_object_or_404(Product.objects.select_related("category"), pk=pk)
    period = _ledger_period(request)

    wb = Workbook()
    ws = wb.active
    ws.title = _sheet_title_for("Stock Ledger", set())
    _write_stock_ledger_sheet(ws, product, period)

    clean_name = product.name.replace(" ", "_").lower()
    return _xlsx_response(
        wb, f"stock_ledger_{clean_name}_{period['token']}.xlsx"
    )


def _parse_id_list(request, param="ids"):
    """Product/customer id list from either GET (`?ids=1,2,3` or `?ids=1&ids=2`)
    or POST (`ids` as either a single comma-string or a repeated field).

    A single sanitiser both places lets the checkboxes in the list templates
    submit either way — a form POST for a CSRF-clean cross-user link, or a
    GET so a bookmarked selection round-trips.
    """
    raw = []
    if request.method == "POST":
        raw = request.POST.getlist(param) or [request.POST.get(param, "")]
    else:
        raw = request.GET.getlist(param) or [request.GET.get(param, "")]

    ids = []
    for chunk in raw:
        for part in (chunk or "").split(","):
            part = part.strip()
            if part.isdigit():
                ids.append(int(part))
    # Preserve first-seen order but drop duplicates — a workbook with two
    # identical sheets is worthless and the sheet-title logic would rename
    # the second one anyway.
    seen = set()
    unique = []
    for pid in ids:
        if pid not in seen:
            seen.add(pid)
            unique.append(pid)
    return unique


@login_required
def stock_ledger_bulk_excel(request):
    """Multiple products' stock ledgers in one workbook — one sheet each.

    Fired by the "Download stock ledger (Excel)" button on the product list
    once at least one row is ticked. Products are read in `Product.Meta.ordering`
    order so the workbook's tabs match the order the operator sees on screen.
    """
    from openpyxl import Workbook

    ids = _parse_id_list(request)
    if not ids:
        messages.error(request, "Pick at least one product first.")
        return redirect("core:product_list")

    products = list(
        Product.objects.filter(pk__in=ids).select_related("category")
    )
    if not products:
        messages.error(request, "None of the picked products exist.")
        return redirect("core:product_list")

    period = _ledger_period(request)

    wb = Workbook()
    # Workbook() ships with a blank default sheet; remove it so the first
    # product owns its own tab rather than starting at the anonymous "Sheet".
    default_ws = wb.active
    wb.remove(default_ws)

    used_titles = set()
    for product in products:
        title_base = f"{product.name} {product.size}".strip() or f"Product {product.pk}"
        ws = wb.create_sheet(title=_sheet_title_for(title_base, used_titles))
        _write_stock_ledger_sheet(ws, product, period)

    stamp = timezone.localdate().isoformat()
    return _xlsx_response(
        wb, f"stock_ledgers_{len(products)}products_{period['token']}_{stamp}.xlsx"
    )


# ----------------------------------------------------------- customer prices
# The same CustomerPrice grid seen from either side: all customers for one
# product, or all products for one customer. Both save through the endpoint
# below, so the two pages can never disagree about what a save does.

#: Timestamp format shared by the first paint and the AJAX reply — a saved row
#: must not drift out of step with the untouched rows around it.
UPDATED_FORMAT = "M j, Y g:i a"

#: Ceiling on one Save All. Comfortably above a full product list, but stops a
#: hand-rolled payload from turning into an unbounded write.
MAX_BULK_ROWS = 500

MALFORMED = "Malformed request — reload the page and try again."


def _format_updated(dt):
    return date_format(timezone.localtime(dt), UPDATED_FORMAT)


@login_required
def product_prices(request, pk):
    """Every customer's negotiated price for one product."""
    product = get_object_or_404(Product.objects.select_related("category"), pk=pk)

    existing = {
        cp.customer_id: cp for cp in CustomerPrice.objects.filter(product=product)
    }

    # Every active party may be priced: a supplier may buy from us too, so
    # negotiated prices for them are a real thing. Only inactive accounts are
    # off the list — unless one is already priced, since hiding the row
    # would hide the data.
    customers = Customer.objects.filter(
        Q(is_active=True) | Q(pk__in=list(existing))
    )

    rows = []
    for customer in customers:
        price = existing.get(customer.pk)
        rows.append(
            {
                "customer": customer,
                "has_custom": price is not None,
                "unit_price": price.unit_price if price else None,
                "updated_at": _format_updated(price.updated_at) if price else "",
            }
        )

    return render(
        request,
        "core/product_prices.html",
        {
            "product": product,
            "rows": rows,
            "custom_count": len(existing),
        },
    )


@login_required
def customer_prices(request, pk):
    """Every product's negotiated price for one customer."""
    customer = get_object_or_404(Customer, pk=pk)

    existing = {
        cp.product_id: cp for cp in CustomerPrice.objects.filter(customer=customer)
    }

    # Same reasoning as above: a retired product that still carries a custom
    # price for this customer stays visible.
    products = Product.objects.select_related("category").filter(
        Q(is_active=True) | Q(pk__in=list(existing))
    )

    rows = []
    for product in products:
        price = existing.get(product.pk)
        rows.append(
            {
                "product": product,
                "has_custom": price is not None,
                "unit_price": price.unit_price if price else None,
                "updated_at": _format_updated(price.updated_at) if price else "",
            }
        )

    return render(
        request,
        "core/customer_prices.html",
        {
            "customer": customer,
            "rows": rows,
            "custom_count": len(existing),
        },
    )


@require_POST
@login_required
def customer_price_save_all(request):
    """Save every edited row of a price table in one request.

    Takes JSON: {"rows": [{"customer_id", "product_id", "unit_price"}, ...]}.
    The whole batch is validated before anything is written, and the write is
    wrapped in one transaction: a single bad row saves nothing. Half-applying
    a batch would leave the operator guessing which half landed.
    """
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)

    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)
    if not rows:
        return JsonResponse({"success": False, "error": "No changes to save."}, status=400)
    if len(rows) > MAX_BULK_ROWS:
        return JsonResponse(
            {
                "success": False,
                "error": f"Too many rows in one save (limit {MAX_BULK_ROWS}).",
            },
            status=400,
        )

    valid = []
    errors = []
    for row in rows:
        if not isinstance(row, dict):
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)

        form = CustomerPriceForm(row)
        if form.is_valid():
            valid.append(form.cleaned_data)
        else:
            # Echo the ids back so the page can pin the message to its row.
            errors.append(
                {
                    "customer_id": str(row.get("customer_id", "")),
                    "product_id": str(row.get("product_id", "")),
                    "error": form.first_error(),
                }
            )

    if errors:
        count = len(errors)
        return JsonResponse(
            {
                "success": False,
                "error": f"Nothing saved — fix {count} row{'' if count == 1 else 's'} and try again.",
                "errors": errors,
            },
            status=400,
        )

    results = []
    with transaction.atomic():
        for data in valid:
            # update_or_create leans on the (customer, product) unique
            # constraint, so two operators saving the same row race to an
            # update rather than to a duplicate row or an IntegrityError.
            price, created = CustomerPrice.objects.update_or_create(
                customer=data["customer_id"],
                product=data["product_id"],
                defaults={"unit_price": data["unit_price"]},
            )
            results.append(
                {
                    "customer_id": str(price.customer_id),
                    "product_id": str(price.product_id),
                    "created": created,
                    "price": f"{price.unit_price:.2f}",
                    "updated_at": _format_updated(price.updated_at),
                }
            )

    return JsonResponse({"success": True, "saved": len(results), "results": results})


# ---------------------------------------------------------------- customers
# Managers may list, view, create and edit. Deleting is super-admin only, and
# so is the credit limit — see CustomerForm.


def _customers():
    """Customers annotated with everything the list and detail pages report.

    `owed` is the positive amount a debtor owes us: balances run negative when
    the customer owes, positive when we owe them.

    `pending_cheques` is the sum of Cheque.amount for cheques we're holding
    against this customer that haven't yet been banked. They were already
    added to Customer.balance when received — so the ledger sees them as
    paid — but for credit-limit purposes they are still promises, not money.
    We add them back to the effective debt so a customer can't stack the
    limit up with pending cheques and buy again on top of them. Once one
    of those cheques deposits, it drops out of this sum and the available
    credit rises automatically.

    Available credit = credit_limit − (owed + pending_cheques), floored at
    zero — someone past their limit has none left, never a negative amount.
    """
    owed = Case(
        When(balance__lt=0, then=Value(0) - F("balance")),
        default=Value(ZERO),
        output_field=MONEY,
    )

    # Pending cheques MUST be a subquery, not Sum("cheques__amount") over a
    # join. This queryset also carries four Count() aggregates over bills,
    # supplier_bills, cheques and custom_prices; Django resolves them all in a
    # single grouped query, and a joined Sum gets multiplied by the row-count
    # of the *other* joins (a Cartesian fan-out). The Counts guard themselves
    # with distinct=True, but a Sum of amounts cannot — distinct would collapse
    # two cheques that happen to share an amount. So a customer with, say, six
    # custom prices had their real 440,000 of pending cheques counted six times
    # (2,640,000), which wiped out their whole available credit to 0. The
    # subquery aggregates on its own, immune to the surrounding joins.
    pending_cheques_sq = (
        Cheque.objects.filter(
            customer=OuterRef("pk"), status=Cheque.Status.PENDING
        )
        .values("customer")
        .annotate(total=Sum("amount"))
        .values("total")
    )

    return (
        Customer.objects.annotate(owed=owed)
        .annotate(
            pending_cheques=Coalesce(
                Subquery(pending_cheques_sq, output_field=MONEY),
                ZERO,
                output_field=MONEY,
            )
        )
        .annotate(
            available_credit=Greatest(
                F("credit_limit") - F("owed") - F("pending_cheques"),
                Value(ZERO),
                output_field=MONEY,
            )
        )
        # distinct=True: without it these four joins multiply each other's rows
        # and every count comes out inflated.
        .annotate(
            bill_count=Count("bills", distinct=True),
            supplier_bill_count=Count("supplier_bills", distinct=True),
            cheque_count=Count("cheques", distinct=True),
            custom_price_count=Count("custom_prices", distinct=True),
        )
        .annotate(
            history_count=F("bill_count") + F("supplier_bill_count") + F("cheque_count")
        )
        # Repeats Customer.Meta.ordering because the annotate()s above group,
        # and a grouped query loses Meta.ordering — see _bills_with_counts.
        .order_by("name")
    )


def _delete_blockers(customer):
    """History that PROTECTs this customer, as printable phrases.

    Takes a customer from `_customers()` — the counts are already annotated.
    """
    counts = [
        (customer.bill_count, "bill"),
        (customer.supplier_bill_count, "supplier bill"),
        (customer.cheque_count, "cheque"),
    ]
    phrases = [f"{n} {label}{'' if n == 1 else 's'}" for n, label in counts if n]

    if len(phrases) <= 1:
        return "".join(phrases)
    return f"{', '.join(phrases[:-1])} and {phrases[-1]}"


def _customer_list_queryset(request):
    """Return the customer-list queryset with identical screen/export filters."""
    query = request.GET.get("q", "").strip()
    kind = request.GET.get("kind", "").strip()
    if kind not in {"customers", "suppliers"}:
        kind = ""
    status = request.GET.get("status", "").strip()
    if status not in {"active", "inactive"}:
        status = ""
    balance_filter = request.GET.get("balance", "").strip()
    if balance_filter not in {"customers_owe", "we_owe"}:
        balance_filter = ""
    sort = request.GET.get("sort", "name").strip()
    sort_options = {"name": ("name", "pk")}
    customers = _customers()
    if query:
        customers = customers.filter(name__icontains=query)
    if kind:
        customers = customers.filter(is_supplier=kind == "suppliers")
    if status:
        customers = customers.filter(is_active=status == "active")
    if balance_filter == "customers_owe":
        customers = customers.filter(balance__lt=0)
    elif balance_filter == "we_owe":
        customers = customers.filter(balance__gt=0)
    sort_options.update({
        "balance_high": (
            "-owed", "name", "pk"
        ) if balance_filter == "customers_owe" else ("-balance", "name", "pk"),
        "balance_low": (
            "owed", "name", "pk"
        ) if balance_filter == "customers_owe" else ("balance", "name", "pk"),
    })
    if sort not in sort_options:
        sort = "name"
    return customers.order_by(*sort_options[sort]), query, kind, status, balance_filter, sort


@login_required
def customer_list(request):
    customers, query, kind, status, balance_filter, sort = _customer_list_queryset(request)

    page_obj = _paginate(request, customers)

    # Summary cards — aggregated over the *full* filtered set, not just this page,
    # so the totals are always consistent regardless of pagination.
    # balance < 0  → customer owes us   (outstanding)
    # balance > 0  → we owe the customer
    balance_totals = customers.aggregate(
        total_outstanding=Coalesce(
            Sum(
                Case(
                    When(balance__lt=0, then=Value(0) - F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )
            ),
            ZERO,
            output_field=MONEY,
        ),
        we_owe=Coalesce(
            Sum(
                Case(
                    When(balance__gt=0, then=F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )
            ),
            ZERO,
            output_field=MONEY,
        ),
    )
    customer_stats = {
        "total_outstanding": balance_totals["total_outstanding"],
        "we_owe": balance_totals["we_owe"],
    }

    # Supplier management stats — cheap aggregates over the full supplier set
    # (not just this page) so the header reads the same on every page.
    supplier_stats = None
    if kind == "suppliers":
        supplier_qs = Customer.objects.filter(is_supplier=True, is_walk_in_account=False)
        totals = supplier_qs.aggregate(
            total_count=Count("pk"),
            total_owed_to=Coalesce(
                Sum(Case(
                    When(balance__gt=0, then=F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )),
                ZERO,
                output_field=MONEY,
            ),
            total_owed_by=Coalesce(
                Sum(Case(
                    When(balance__lt=0, then=Value(0) - F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )),
                ZERO,
                output_field=MONEY,
            ),
        )
        supplier_stats = {
            "count": totals["total_count"],
            "we_owe": totals["total_owed_to"],
            "they_owe": totals["total_owed_by"],
        }

    # For the browser's native <datalist> autocomplete on the search box.
    # A flat list of names — the datalist shows matches as the operator
    # types and Enter submits the form as it already would. Suppliers /
    # inactive customers are still in the list because searching for one
    # you can't see anywhere else is still useful.
    suggest_names = list(
        Customer.objects.filter(is_walk_in_account=False)
        .order_by("name")
        .values_list("name", flat=True)
    )

    return render(
        request,
        "core/customer_list.html",
        {
            "page_obj": page_obj,
            "customers": page_obj.object_list,
            "query": query,
            "kind": kind,
            "status": status,
            "is_filtered": bool(query or kind or status or balance_filter),
            "balance_filter": balance_filter,
            "sort": sort,
            "customer_stats": customer_stats,
            "supplier_stats": supplier_stats,
            "suggest_names": suggest_names,
        },
    )



@login_required
def customer_contacts(request):
    """Customer Details page — search, view and quick-edit contact info
    (name, phone, email, address) for any existing customer.
    This is a dedicated contacts directory; it does NOT create new customers.
    """
    query = request.GET.get("q", "").strip()
    pk = request.GET.get("pk")
    selected = None
    save_success = False

    # Build the list (exclude walk-in holding account)
    customers = Customer.objects.filter(is_walk_in_account=False).order_by("name")
    if query:
        customers = customers.filter(
            Q(name__icontains=query)
            | Q(phone__icontains=query)
            | Q(email__icontains=query)
        )

    # Load the selected customer for the detail/edit panel
    if pk:
        try:
            selected = Customer.objects.get(pk=pk, is_walk_in_account=False)
        except Customer.DoesNotExist:
            selected = None

    # Handle inline edit POST
    if request.method == "POST" and selected:
        # Only update contact fields — never touch balance/credit_limit/flags
        selected.name = request.POST.get("name", selected.name).strip() or selected.name
        selected.phone = request.POST.get("phone", "").strip()
        selected.email = request.POST.get("email", "").strip()
        selected.address = request.POST.get("address", "").strip()
        selected.save(update_fields=["name", "phone", "email", "address"])
        messages.success(request, f"Contact details for '{selected.name}' saved.")
        save_success = True

    return render(
        request,
        "core/customer_contacts.html",
        {
            "customers": customers,
            "query": query,
            "selected": selected,
            "save_success": save_success,
        },
    )


@login_required
def customer_list_excel(request):
    """Export the list of customers/suppliers to an Excel sheet.
    Respects any active filters (query q, kind, status).
    """
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, Alignment, Border, Side, PatternFill
    from django.utils import timezone

    customers, query, kind, status, balance_filter, sort = _customer_list_queryset(request)

    # Aggregate stats over the exported set
    balance_totals = customers.aggregate(
        total_outstanding=Coalesce(
            Sum(
                Case(
                    When(balance__lt=0, then=Value(0) - F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )
            ),
            ZERO,
            output_field=MONEY,
        ),
        we_owe=Coalesce(
            Sum(
                Case(
                    When(balance__gt=0, then=F("balance")),
                    default=Value(ZERO),
                    output_field=MONEY,
                )
            ),
            ZERO,
            output_field=MONEY,
        ),
        total_limit=Coalesce(Sum("credit_limit"), ZERO, output_field=MONEY),
        total_avail=Coalesce(Sum("available_credit"), ZERO, output_field=MONEY),
        total_count=Count("pk"),
    )

    wb = Workbook()
    ws = wb.active
    ws.title = "Customer List"

    # Style definitions
    thin = Side(style="thin")
    border_all = Border(top=thin, bottom=thin, left=thin, right=thin)
    bold = Font(bold=True)
    bold_large = Font(bold=True, size=14)
    center = Alignment(horizontal="center", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    left = Alignment(horizontal="left", vertical="center")

    header_fill = PatternFill("solid", fgColor="1F2937") # Dark gray
    header_font = Font(bold=True, color="FFFFFF")
    
    # Highlight lines where balance indicates they owe us (outstanding) or we owe them
    fill_outstanding = PatternFill("solid", fgColor="FFF1F2") # Rose tint
    fill_we_owe = PatternFill("solid", fgColor="ECFDF5") # Emerald tint
    fill_normal = PatternFill("solid", fgColor="FFFFFF")

    # Set Column Widths (8 columns A-H)
    ws.column_dimensions["A"].width = 30 # Name
    ws.column_dimensions["B"].width = 16 # Phone
    ws.column_dimensions["C"].width = 32 # Address
    ws.column_dimensions["D"].width = 16 # Balance
    ws.column_dimensions["E"].width = 16 # Credit Limit
    ws.column_dimensions["F"].width = 18 # Available Credit
    ws.column_dimensions["G"].width = 15 # Type
    ws.column_dimensions["H"].width = 12 # Status

    # --- Title Block ---
    report_title = "Senovka Plastics — Customer List"
    if kind == "suppliers":
        report_title = "Senovka Plastics — Supplier List"
    ws["A1"] = report_title
    ws["A1"].font = bold_large
    ws.merge_cells("A1:H1")

    now = timezone.localtime(timezone.now())
    ws["A2"] = f"Exported: {now.strftime('%d %b %Y, %I:%M %p')}"
    ws["A2"].font = Font(italic=True)
    ws.merge_cells("A2:H2")

    # --- Summary Metrics Block ---
    ws["A4"] = "Total Count"; ws["B4"] = balance_totals["total_count"]
    ws["C4"] = "Total Outstanding (They Owe)"; ws["D4"] = float(balance_totals["total_outstanding"])
    ws["E4"] = "Total We Owe"; ws["F4"] = float(balance_totals["we_owe"])
    ws["G4"] = "Total Credit Limit"; ws["H4"] = float(balance_totals["total_limit"])

    ws["B4"].font = bold; ws["D4"].font = bold; ws["F4"].font = bold; ws["H4"].font = bold
    for cell_addr in ["A4", "C4", "E4", "G4"]:
        ws[cell_addr].font = Font(bold=True)

    # --- Table Header ---
    headers = [
        "Name", "Phone", "Address", "Balance", "Credit Limit", 
        "Available Credit", "Type", "Status"
    ]
    header_row = 6
    for idx, name in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border_all

    # --- Item Rows ---
    row_num = header_row + 1
    for customer in customers:
        # Determine styling & coloring based on balance
        row_fill = fill_normal
        if customer.balance < 0:
            row_fill = fill_outstanding
        elif customer.balance > 0:
            row_fill = fill_we_owe

        # Type text
        if customer.is_supplier:
            cust_type = "Supplier"
        else:
            cust_type = "Customer"

        # Status text
        cust_status = "Active" if customer.is_active else "Inactive"

        # Write cells
        c_name = ws.cell(row=row_num, column=1, value=customer.name)
        c_phone = ws.cell(row=row_num, column=2, value=customer.phone or "—")
        c_addr = ws.cell(row=row_num, column=3, value=customer.address or "—")
        c_bal = ws.cell(row=row_num, column=4, value=float(customer.balance))
        c_limit = ws.cell(row=row_num, column=5, value=float(customer.credit_limit))
        c_avail = ws.cell(row=row_num, column=6, value=float(customer.available_credit))
        c_type = ws.cell(row=row_num, column=7, value=cust_type)
        c_status = ws.cell(row=row_num, column=8, value=cust_status)

        # Formatting
        c_name.alignment = left
        c_phone.alignment = center
        c_addr.alignment = left
        c_bal.alignment = right
        c_limit.alignment = right
        c_avail.alignment = right
        c_type.alignment = center
        c_status.alignment = center

        for cell in (c_bal, c_limit, c_avail):
            cell.number_format = "#,##0.00"

        # Apply borders and fills to all cells in the row
        for c_idx in range(1, 9):
            cell = ws.cell(row=row_num, column=c_idx)
            cell.border = border_all
            cell.fill = row_fill

        row_num += 1

    # Add double line for totals at the bottom
    totals_row = row_num
    ws.cell(row=totals_row, column=1, value="Totals").font = bold
    ws.cell(row=totals_row, column=4, value=float(sum((c.balance for c in customers), ZERO))).font = bold
    ws.cell(row=totals_row, column=5, value=float(balance_totals["total_limit"])).font = bold
    ws.cell(row=totals_row, column=6, value=float(balance_totals["total_avail"])).font = bold

    ws.cell(row=totals_row, column=4).number_format = "#,##0.00"
    ws.cell(row=totals_row, column=5).number_format = "#,##0.00"
    ws.cell(row=totals_row, column=6).number_format = "#,##0.00"

    ws.cell(row=totals_row, column=4).alignment = right
    ws.cell(row=totals_row, column=5).alignment = right
    ws.cell(row=totals_row, column=6).alignment = right

    double_border = Border(top=thin, bottom=Side(style="double"))
    for c_idx in range(1, 9):
        cell = ws.cell(row=totals_row, column=c_idx)
        cell.border = double_border

    # --- Write stream ---
    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    
    file_label = "customers" if kind != "suppliers" else "suppliers"
    filename_date = now.strftime("%Y-%m-%d")
    response["Content-Disposition"] = (
        f'attachment; filename="{file_label}_list_{filename_date}.xlsx"'
    )
    return response


@login_required
def customer_detail(request, pk):
    customer = get_object_or_404(_customers(), pk=pk)

    # The adjustments table and its modal are super-admin only, but the query
    # runs regardless so a manager viewing the page does not see a suddenly
    # missing section on reload after a role change.
    adjustments = customer.balance_adjustments.select_related("adjusted_by")
    page_obj = _paginate(request, adjustments)

    return render(
        request,
        "core/customer_detail.html",
        {
            "customer": customer,
            "blockers": _delete_blockers(customer),
            "adjustment_form": CustomerBalanceAdjustmentForm(),
            "adjustments_page": page_obj,
            "adjustments": page_obj.object_list,
        },
    )


def _apply_adjustment(customer, adjustment_type, amount):
    """Move Customer.balance by one adjustment, in the direction of its type.

    Not called anywhere Customer.balance is already touched — this is the only
    thing that should ever move it from an adjustment, so any change to that
    rule lives here.
    """
    if adjustment_type == CustomerBalanceAdjustment.Type.CREDIT:
        Customer.objects.filter(pk=customer.pk).update(balance=F("balance") + amount)
    else:
        Customer.objects.filter(pk=customer.pk).update(balance=F("balance") - amount)


def _reverse_adjustment(customer, adjustment_type, amount):
    """Undo one adjustment's effect on Customer.balance.

    An edit reverses the old row before applying the new one, and a delete
    reverses the row on its way out. Kept separate from `_apply_adjustment`
    even though it is the mirror: reading `reverse` at the call site is
    clearer than reading `apply(opposite_type)`.
    """
    if adjustment_type == CustomerBalanceAdjustment.Type.CREDIT:
        Customer.objects.filter(pk=customer.pk).update(balance=F("balance") - amount)
    else:
        Customer.objects.filter(pk=customer.pk).update(balance=F("balance") + amount)


@require_POST
@task_permission_required
def customer_adjustment_create(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    form = CustomerBalanceAdjustmentForm(request.POST)

    if not form.is_valid():
        messages.error(request, f"Adjustment not saved: {form.first_error()}")
        return redirect("core:customer_detail", pk=customer.pk)

    with transaction.atomic():
        adjustment = form.save(commit=False)
        adjustment.customer = customer
        adjustment.adjusted_by = request.user
        adjustment.save()
        _apply_adjustment(customer, adjustment.adjustment_type, adjustment.amount)

    sign = "+" if adjustment.adjustment_type == CustomerBalanceAdjustment.Type.CREDIT else "-"
    messages.success(
        request,
        f"Balance adjustment {sign}{adjustment.amount:,.2f} recorded for "
        f"{customer.name}.",
    )
    return redirect("core:customer_detail", pk=customer.pk)


@require_POST
@task_permission_required
def customer_adjustment_edit(request, pk, adjustment_pk):
    customer = get_object_or_404(Customer, pk=pk)
    adjustment = get_object_or_404(
        CustomerBalanceAdjustment, pk=adjustment_pk, customer=customer
    )
    form = CustomerBalanceAdjustmentForm(request.POST, instance=adjustment)

    if not form.is_valid():
        messages.error(request, f"Adjustment not saved: {form.first_error()}")
        return redirect("core:customer_detail", pk=customer.pk)

    with transaction.atomic():
        # Reverse the row as it stood before the edit, so the balance walks
        # from the pre-edit total to the new one and never counts either the
        # old amount or the new amount twice — the same shape as _reverse_bill.
        _reverse_adjustment(customer, adjustment.adjustment_type, adjustment.amount)

        edited = form.save(commit=False)
        # adjusted_by tracks the person of record for the current values, not
        # the person who wrote the row first. That matches how BillEditAudit
        # attributes edits.
        edited.adjusted_by = request.user
        edited.save()
        _apply_adjustment(customer, edited.adjustment_type, edited.amount)

    messages.success(request, f"Adjustment updated for {customer.name}.")
    return redirect("core:customer_detail", pk=customer.pk)


@require_POST
@task_permission_required
def customer_adjustment_delete(request, pk, adjustment_pk):
    customer = get_object_or_404(Customer, pk=pk)
    adjustment = get_object_or_404(
        CustomerBalanceAdjustment, pk=adjustment_pk, customer=customer
    )

    with transaction.atomic():
        _reverse_adjustment(customer, adjustment.adjustment_type, adjustment.amount)
        adjustment.delete()

    messages.success(request, f"Adjustment removed from {customer.name}.")
    return redirect("core:customer_detail", pk=customer.pk)


@login_required
def customer_create(request):
    form = CustomerForm(
        request.POST or None, is_super_admin=_is_super_admin(request.user),
        allow_balance=request.user.has_erp_permission("balances.opening_edit")
    )

    if request.method == "POST" and form.is_valid():
        customer = form.save()
        messages.success(request, f"Customer '{customer.name}' was created.")
        return redirect("core:customer_list")

    return render(
        request,
        "core/customer_form.html",
        {"form": form, "is_edit": False},
    )


@login_required
def customer_update(request, pk):
    customer = get_object_or_404(Customer, pk=pk)
    form = CustomerForm(
        request.POST or None,
        instance=customer,
        is_super_admin=_is_super_admin(request.user),
        allow_balance=request.user.has_erp_permission("balances.opening_edit"),
    )

    if request.method == "POST" and form.is_valid():
        customer = form.save()
        messages.success(request, f"Customer '{customer.name}' was updated.")
        return redirect("core:customer_list")

    return render(
        request,
        "core/customer_form.html",
        {"form": form, "customer": customer, "is_edit": True},
    )


def _parse_date(raw):
    """A GET date, or None. An unparsable one is ignored rather than 500ing."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return parse_date(raw)
    except ValueError:
        # Well-formed but impossible, e.g. 2026-02-31.
        return None


def _edit_history(audits):
    """A bill's edits as the ledger shows them, oldest first, plus one line of
    text for the printed/exported ledger.

    Each edit is annotated onto the bill's own row rather than given a row of
    its own: the row's amount already is the post-edit total, so a separate
    row carrying the difference would count it twice.
    """
    edits = []
    for audit in sorted(audits, key=lambda a: (a.edit_date, a.pk)):
        prev, new = audit.previous_total, audit.new_total
        known = prev is not None and new is not None
        edits.append(
            {
                "date": audit.edit_date,
                "reason": getattr(audit, "reason", ""),
                "previous_total": prev,
                "new_total": new,
                "difference": (new - prev) if known else None,
            }
        )
    parts = []
    for e in edits:
        text = f"Edited {e['date']:%d %b %Y}"
        if e["difference"] is not None:
            text += (
                f": {e['previous_total']:,.2f} → {e['new_total']:,.2f}"
                f" ({e['difference']:+,.2f})"
            )
        if e["reason"]:
            text += f" — {e['reason']}"
        parts.append(text)
    return edits, "; ".join(parts)


def _ledger_rows(customer, from_date=None, to_date=None):
    """Every ledger line for one customer, oldest first, with a running balance.

    Four sources land in one column layout:
      Sale      — a bill, what they now owe us            -> SALE
      Payment   — cash/cheque taken against a bill        -> CHE/CASH
      Purchase  — a supplier bill, what we owe them back  -> CHE/CASH
      Edit note — a bill was rewritten, and why           -> neither

    The edit note is the odd one out: it carries no amount, because an edit's
    figures are already in the sale row it rewrote. It is here so the ledger
    can account for a figure changing under a reader who saw the old one.

    The running balance is accumulated here rather than in the template: each
    row depends on every row before it, which a template cannot express
    without carrying state.

    Cancelled bills and their payments are left out — a cancelled sale is not
    owed, so including it would overstate the balance.
    """
    entries = []

    for bill in customer.bills.exclude(status=Bill.Status.CANCELLED).prefetch_related(
        "edit_audits"
    ):
        edits, edit_note = _edit_history(bill.edit_audits.all())
        # Delivery and discount are folded into total_amount already; spelled
        # out here so the ledger reads as more than a bare "Sale" whenever
        # either moved the figure.
        extra = []
        if bill.delivery_charge:
            extra.append(f"+{bill.delivery_charge:.2f} delivery")
        if bill.discount_amount:
            pct = f" ({bill.discount_percent:g}%)" if bill.discount_percent else ""
            extra.append(f"-{bill.discount_amount:.2f} discount{pct}")
        # bill.bill_number, not bill.pk: that's the number the bill list and
        # every other ledger search by, and this row's number has to match it.
        bill_label = f"#{bill.bill_number:04d}" if bill.bill_number else f"#{bill.pk:04d}"
        description = f"Sale {bill_label}" + (f" ({', '.join(extra)})" if extra else "")

        entries.append(
            {
                "date": bill.bill_date,
                "kind": 0,  # a sale precedes same-day money against it
                "pk": bill.pk,
                "description": description,
                "sale": bill.total_amount,
                "credit": None,
                "is_note": False,
                # Carried through so the ledger row can offer a "Pay" link on a
                # bill that still owes money. Everything else lands as None so
                # the template can guard on it with a single check.
                "bill_pk": bill.pk,
                "bill_number": bill.bill_number,
                "remaining": bill.remaining_balance,
                # Highlighted on screen; see _edit_history.
                "edits": edits,
                "edit_note": edit_note,
            }
        )

    # Bill-edit audit notes are deliberately NOT shown on the ledger: they
    # carry no money and only clutter a customer's account with correction
    # history. The BillEditAudit rows are still written on every edit (see
    # _update_bill) and remain in the database for audit — this just keeps
    # them off the customer-facing ledger, on screen and in exports alike.

    for supplier_bill in customer.supplier_bills.exclude(
        status=SupplierBill.Status.CANCELLED
    ).prefetch_related("edit_audits"):
        note = supplier_bill.notes.strip()
        edits, edit_note = _edit_history(supplier_bill.edit_audits.all())
        entries.append(
            {
                "date": supplier_bill.bill_date,
                "kind": 1,
                "pk": supplier_bill.pk,
                "description": f"Purchase - {note}" if note else "Purchase",
                "sale": None,
                "credit": supplier_bill.total_amount,
                "is_note": False,
                "edits": edits,
                "edit_note": edit_note,
            }
        )

    for discount in SupplierBillPaymentDiscount.objects.filter(
        supplier_bill__supplier=customer, reversed_at__isnull=True
    ).exclude(supplier_bill__status=SupplierBill.Status.CANCELLED):
        entries.append(
            {
                "date": timezone.localtime(discount.applied_at).date(),
                "kind": 2,
                "pk": discount.pk,
                "description": (
                    f"Supplier Bill Discount - Bill #{discount.supplier_bill_id}"
                    f" ({discount.reason})"
                ),
                "sale": discount.amount,
                "credit": None,
                "is_note": False,
                "sort_time": discount.applied_at,
            }
        )

    payments = (
        Payment.objects.filter(bill__customer=customer)
        .exclude(bill__status=Bill.Status.CANCELLED)
        # A held cheque never became money, and the customer's balance has
        # had it taken back off. Leaving the payment here would walk the
        # running balance away from the account itself. A bounced cheque
        # stays in, though — see the "Returned Cheque" entries below, which
        # reverse it right back out so the story reads as what happened
        # (money in, then money taken back) rather than as if it never came.
        .exclude(cheques__status=Cheque.Status.HELD)
        .select_related("bill")
    )
    for payment in payments:
        cheque = payment.cheques.filter(
            status__in=[Cheque.Status.PENDING, Cheque.Status.DEPOSITED, Cheque.Status.BOUNCED]
        ).order_by("pk").first()
        entries.append(
            {
                # paid_at is a moment; the ledger reports days.
                "date": cheque.received_date if cheque else timezone.localdate(payment.paid_at),
                "kind": 2,
                "pk": payment.pk,
                "description": f"{payment.get_method_display()} received",
                "sale": None,
                "credit": payment.amount,
                "is_note": False,
                "payment_pk": payment.pk,
                # A bounced or held cheque's payment can't be edited from the
                # ledger (see customer_payment_edit) — don't offer a link that
                # would only bounce back with an error.
                "payment_editable": (
                    payment.method in {
                        Payment.Method.CASH,
                        Payment.Method.CHEQUE,
                        Payment.Method.TRANSFER,
                    }
                    and not payment.cheques.filter(
                        status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
                    ).exists()
                ),
                "payment_deletable": payment.settlement_id is None,
                "sort_time": payment.paid_at,
            }
        )

    # Detached payments — money booked against the customer without a bill
    # behind it. On a regular customer's ledger this is money WE received
    # (opening-balance settlement, top-up sitting as credit — see
    # _allocate_settlement's spillover). On a supplier's ledger the very same
    # shape of row (Payment.bill is null, Payment.customer set) is money WE
    # paid OUT — the spillover from _allocate_supplier_bill_payment when a
    # payment outran the bill it was made against. A Customer row is either a
    # sales customer or a supplier, never both, so is_supplier alone is
    # enough to tell the two apart.
    direct_payments = (
        Payment.objects.filter(bill__isnull=True, customer=customer, settlement__isnull=True)
        .exclude(cheques__status=Cheque.Status.HELD)
    )
    for payment in direct_payments:
        cheque = payment.cheques.order_by("pk").first()
        if customer.is_supplier:
            entries.append(
                {
                    "date": cheque.received_date if cheque else timezone.localdate(payment.paid_at),
                    "kind": 2,
                    "pk": payment.pk,
                    "description": (
                        f"Supplier Bill Payment - {payment.get_method_display()} "
                        "(credit against account)"
                    ),
                    "sale": payment.amount,
                    "credit": None,
                    "is_note": False,
                    "payment_pk": payment.pk,
                    "payment_editable": (
                        payment.method in {
                            Payment.Method.CASH,
                            Payment.Method.CHEQUE,
                            Payment.Method.TRANSFER,
                        }
                        and not payment.cheques.filter(
                            status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
                        ).exists()
                    ),
                    "payment_deletable": True,
                    "sort_time": payment.paid_at,
                }
            )
        else:
            entries.append(
                {
                    "date": cheque.received_date if cheque else timezone.localdate(payment.paid_at),
                    "kind": 2,
                    "pk": payment.pk,
                    "description": f"{payment.get_method_display()} received (against balance)",
                    "sale": None,
                    "credit": payment.amount,
                    "is_note": False,
                    "payment_pk": payment.pk,
                    "payment_editable": (
                        payment.method in {
                            Payment.Method.CASH,
                            Payment.Method.CHEQUE,
                            Payment.Method.TRANSFER,
                        }
                        and not payment.cheques.filter(
                            status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
                        ).exists()
                    ),
                    "payment_deletable": True,
                    "sort_time": payment.paid_at,
                }
            )

    # Each account settlement is one ledger transaction, irrespective of its methods.
    for settlement in customer.account_settlements.all():
        active = settlement.status == CustomerSettlement.Status.ACTIVE
        entries.append({
            "date": settlement.settlement_date, "kind": 2, "pk": settlement.pk,
            "description": f"Outstanding Balance Settlement {settlement.reference}" + ("" if active else f" · {settlement.get_status_display()}"),
            "sale": None, "credit": settlement.amount if active else None,
            "is_note": not active, "settlement": settlement,
            "payment_editable": False, "sort_time": settlement.created_at,
            "payment_ids": list(settlement.payments.values_list("pk", flat=True)),
        })

    # A held cheque is deliberately not a credit, but it remains an important
    # dated event on the account so the customer can see why the payment is
    # not currently reducing the amount owed.
    held_cheques = customer.cheques.filter(status=Cheque.Status.HELD).exclude(
        payment__bill__status=Bill.Status.CANCELLED
    )
    for cheque in held_cheques:
        entries.append(
            {
                # The held event belongs to the date the cheque was received
                # (or issued to a supplier), not its future maturity date.
                # Using maturity_date makes a held cheque disappear from the
                # month in which the operator actually recorded it.
                "date": cheque.received_date,
                "kind": 3,
                "pk": cheque.pk,
                "description": (
                    f"Held Cheque - {cheque.cheque_no} ({cheque.bank_name})"
                    f" · Maturity {cheque.maturity_date:%d %b %Y}"
                ),
                "sale": None,
                "credit": None,
                "is_note": True,
                "is_held_cheque": True,
            }
        )

    # Supplier Bill Payments — money paid OUT against a specific supplier
    # bill. The mirror of the `payments` block above: a payment there brings
    # money in (credit, balance falls); a payment here sends money out
    # (sale, balance rises — see _allocate_supplier_bill_payment for the sign
    # reasoning). Cancelled bills are excluded, matching every other section
    # here.
    supplier_payments = (
        Payment.objects.filter(supplier_bill__supplier=customer)
        .exclude(supplier_bill__status=SupplierBill.Status.CANCELLED)
        .select_related("supplier_bill")
    )
    for payment in supplier_payments:
        entries.append(
            {
                "date": timezone.localdate(payment.paid_at),
                "kind": 2,
                "pk": payment.pk,
                "description": (
                    f"Supplier Bill Payment - {payment.get_method_display()} "
                    f"(Bill #{payment.supplier_bill_id})"
                ),
                "sale": payment.amount,
                "credit": None,
                "is_note": False,
                "payment_pk": payment.pk,
                "payment_editable": (
                    payment.method in {
                        Payment.Method.CASH,
                        Payment.Method.CHEQUE,
                        Payment.Method.TRANSFER,
                    }
                    and not payment.cheques.filter(
                        status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
                    ).exists()
                ),
                "payment_deletable": True,
                "sort_time": payment.paid_at,
            }
        )

    # Returned (bounced) cheques — one line per cheque currently bounced,
    # reversing the credit its "... received" line above still carries. Kept
    # as its own entry, dated the day it was marked bounced, rather than
    # folded silently into the original line: the ledger should read as what
    # happened (money came in, then went back out) not as if it never came.
    #
    # Excludes a cheque against a cancelled bill's payment, mirroring the
    # `payments` query above — a cancelled sale's money never counted either.
    returned_cheques = customer.cheques.filter(status=Cheque.Status.BOUNCED).exclude(
        payment__bill__status=Bill.Status.CANCELLED
    )
    for cheque in returned_cheques:
        entries.append(
            {
                # bounced_at is set the moment a cheque lands on Bounced (see
                # _move_balance_for_cheque). A cheque bounced before that field
                # existed has none — fall back to its maturity date, the
                # closest date on record to when it would have come back.
                "date": cheque.bounced_at or cheque.maturity_date,
                "kind": 3,  # after same-day payments, so it reads as the reversal it is
                "pk": cheque.pk,
                "description": f"Returned Cheque - {cheque.cheque_no} ({cheque.bank_name})",
                "sale": cheque.amount,
                "credit": None,
                "is_note": False,
                # Flags the on-screen row for a "Returned" badge, same idea as
                # the Opening Balance row's — see customer_ledger.html.
                "is_returned_cheque": True,
            }
        )

    # Manual adjustments book like a payment or a charge — a credit reduces
    # what the customer owes us, a debit adds to it — so they share the sale
    # and credit columns. The description carries the reason so a reader who
    # only has the printed ledger can see why the balance moved.
    for adjustment in customer.balance_adjustments.all():
        is_credit = adjustment.adjustment_type == CustomerBalanceAdjustment.Type.CREDIT
        sign = "+" if is_credit else "-"
        entries.append(
            {
                "date": adjustment.adjustment_date,
                "kind": 2,
                "pk": adjustment.pk,
                "description": f"Balance Adjustment ({sign}) — {adjustment.reason}",
                "sale": None if is_credit else adjustment.amount,
                "credit": adjustment.amount if is_credit else None,
                "is_note": False,
                # Highlighted on screen so a manual move stands out from
                # ordinary trading.
                "is_adjustment": True,
                "adjustment_reason": adjustment.reason,
                "adjustment_sign": sign,
                "sort_time": adjustment.created_at,
            }
        )

    # Returned goods credit the customer, like a payment: what they owe us
    # falls by the value of what came back. The description spells out every
    # line so the printed and exported ledgers, which only carry this text,
    # still show what was returned; the screen draws `return_lines` instead.
    # Kind 4 sorts it after anything else on its day — goods come back after
    # they were sold — and keeps its created_at off every other row's
    # tie-break.
    customer_returns = customer.returns.select_related("bill").prefetch_related(
        "items__product"
    )
    for ret in customer_returns:
        lines = [
            {
                "product": str(item.product),
                "qty": item.qty,
                "unit_price": item.unit_price,
                "line_total": item.line_total,
                "reason": item.reason_text,
                "restocked": item.restocked,
            }
            for item in ret.items.all()
        ]
        bill_part = f" · Bill {_bill_label(ret.bill)}" if ret.bill else ""
        detail = "; ".join(
            f"{line['product']} × {_qty_text(line['qty'])} @ {line['unit_price']:,.2f}"
            f" = {line['line_total']:,.2f} ({line['reason']})"
            for line in lines
        )
        entries.append(
            {
                "date": ret.return_date,
                "kind": 4,
                "pk": ret.pk,
                "description": f"Returned Items {ret.reference_no}{bill_part}: {detail}",
                "sale": None,
                "credit": ret.total_amount,
                "is_note": False,
                "sort_time": ret.created_at,
                "return_pk": ret.pk,
                "return_ref": ret.reference_no,
                "return_bill": _bill_label(ret.bill) if ret.bill else "",
                "return_lines": lines,
            }
        )

    entries = consolidate_ledger_payments(entries)

    # ── Opening balance ──────────────────────────────────────────────────
    # The system went live after these customers already had money on their
    # accounts, so a customer's balance is not fully explained by the bills and
    # payments recorded here — part of it is pre-system debt. Without a first
    # line for that, the running balance starts at zero and never reaches the
    # customer's real current balance.
    #
    # We do not store the opening figure; we DERIVE it, so it can never drift
    # from the truth. Customer.balance is the authority (negative = owes us),
    # and the ledger convention is the opposite (positive = owes us), so the
    # customer's balance in ledger terms is `-customer.balance`. Everything the
    # ledger already records nets to `movements`. Whatever is left over —
    # current balance minus recorded movements — is what they must have started
    # with on the system-start date. By construction this makes the final
    # running balance land exactly on the current balance.
    #
    # Computed over ALL entries, before any date filter, so a filtered view
    # still reports the true all-time opening rather than a windowed fragment.
    movements = sum(
        ((e["sale"] or ZERO) - (e["credit"] or ZERO) for e in entries), ZERO
    )
    derived_opening = -customer.balance - movements
    opening = (
        customer.opening_balance
        if customer.opening_balance is not None
        else derived_opening
    )

    # The opening line is dated to the first of the month the account was
    # opened: a customer created in August opens on 1 August, one carried over
    # from before go-live opens on the system-start date (the back-fill set
    # their created_at there). Falls back to the system-start date if
    # created_at is somehow unset.
    if customer.opening_balance_date:
        opening_date = customer.opening_balance_date
    elif customer.created_at:
        opened = timezone.localtime(customer.created_at).date()
        opening_date = opened.replace(day=1)
    else:
        opening_date = SYSTEM_START_DATE

    # The opening line is a required ledger boundary, even when its amount is
    # zero. If a legacy opening date falls after recorded activity, move only
    # the display date back to the first transaction so the opening remains
    # the first chronological row without changing any historical data.
    transaction_dates = [e["date"] for e in entries]
    if transaction_dates:
        opening_date = min(opening_date, min(transaction_dates))

    opening_entry = {
        # Given a kind that sorts ahead of any real transaction on its day, so
        # it is always the first line.
        "date": opening_date,
        "kind": -1,
        "pk": 0,
        "description": "Opening Balance",
        "sale": opening if opening >= ZERO else None,
        "credit": -opening if opening < ZERO else None,
        "is_note": False,
        "is_opening": True,
        "opening_editable": True,
    }
    entries.append(opening_entry)

    if from_date:
        entries = [e for e in entries if e["date"] >= from_date]
    if to_date:
        entries = [e for e in entries if e["date"] <= to_date]

    # pk breaks the last tie, so two rows on one day never swap between loads.
    #
    # The third element is (has_a_sort_time, sort_time-or-pk): entries without
    # a sort_time never get compared against another entry's actual datetime,
    # because the leading bool already decides the ordering whenever the two
    # sides differ — Python's tuple comparison stops at the first unequal
    # element. Mixing a bare `e.get("sort_time") or ""` straight into the key
    # is what used to blow up with "'<' not supported between instances of
    # 'str' and 'datetime.datetime'" the moment two same-day, same-kind
    # entries disagreed on whether they carried one (e.g. a payment next to a
    # balance adjustment).
    entries.sort(
        key=lambda e: (
            e["date"],
            e["kind"],
            e.get("sort_time") is not None,
            e.get("sort_time") or e["pk"],
            e["pk"],
        )
    )

    balance = ZERO
    for entry in entries:
        balance += (entry["sale"] or ZERO) - (entry["credit"] or ZERO)
        entry["balance"] = balance

    return entries


def _customer_ledger_period_slice(rows, start, end):
    """Return a customer ledger window and its display totals.

    `rows` already carries balances calculated across the complete history.
    Filtering here therefore changes only what is shown; it never rebuilds or
    mutates the stored transaction values or their running balances.
    """
    prior_balance = None
    in_period = []
    for row in rows:
        if start is not None and row["date"] < start:
            prior_balance = row["balance"]
            continue
        if end is not None and row["date"] > end:
            continue
        in_period.append(row)

    opening = prior_balance if prior_balance is not None else (rows[0]["balance"] if rows else ZERO)
    closing = in_period[-1]["balance"] if in_period else opening
    return in_period, {
        "opening": opening,
        "total_sale": sum((row["sale"] or ZERO for row in in_period), ZERO),
        "total_credit": sum((row["credit"] or ZERO for row in in_period), ZERO),
        "closing_balance": closing,
    }


@login_required
def customer_ledger(request, pk):
    customer = get_object_or_404(_customers(), pk=pk)

    period = _ledger_period(request)
    all_rows = _ledger_rows(customer)
    rows, stats = _customer_ledger_period_slice(
        all_rows, period["start"], period["end"]
    )
    from_date = period["from_date"]
    to_date = period["to_date"]
    edit_payment = None
    edit_form = None
    edit_opening = request.GET.get("edit_opening") == "1"
    opening_form = None
    if edit_opening:
        opening_row = next((row for row in rows if row.get("is_opening")), None)
        if opening_row:
            opening_form = OpeningBalanceEditForm(initial={
                "opening_date": opening_row["date"],
                "amount": (
                    opening_row["sale"]
                    if opening_row["sale"] is not None
                    else -(opening_row["credit"] or ZERO)
                ),
                "reason": "",
            })
    edit_id = request.GET.get("edit_payment", "")
    if edit_id.isdigit() and request.user.role == User.Role.SUPER_ADMIN:
        edit_payment = next(
            (payment for payment in Payment.objects.filter(
                Q(bill__customer=customer)
                | Q(supplier_bill__supplier=customer)
                | Q(customer=customer),
                pk=int(edit_id),
                settlement__isnull=True,
            ).exclude(
                cheques__status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
            )),
            None,
        )
        if edit_payment:
            edit_form = PaymentEditForm(initial={
                "paid_date": timezone.localtime(edit_payment.paid_at).date(),
                "amount": edit_payment.amount,
                "reason": "",
            })

    # _ledger_rows stays whole and the totals below are taken over all of it:
    # the running balance in each row is the sum of every row before it, and
    # the closing balance is the last row's. Only the display is paged.
    #
    # The PDF calls _ledger_rows itself and never sees this — a printed ledger
    # is the whole account, not page 1 of it.
    page_obj = _paginate(
        request, list(reversed(rows)), settings.PAGINATE_BY_REPORTS
    )

    # Top-card current balance in the ledger's own convention (positive = owes
    # us), so the number the reader sees at the top is the same number the
    # running balance lands on at the bottom. The opening-balance line in
    # _ledger_rows guarantees the all-time ledger closes exactly here.
    current_balance = -customer.balance

    return render(
        request,
        "core/customer_ledger.html",
        {
            "customer": customer,
            "page_obj": page_obj,
            "rows": page_obj.object_list,
            "from_date": from_date,
            "to_date": to_date,
            "month_filter": period["month_filter"],
            "period": period,
            "is_filtered": not period["is_all_time"],
            "total_sale": stats["total_sale"],
            "total_credit": stats["total_credit"],
            "closing_balance": stats["closing_balance"],
            # Positive = owes us (matches the ledger rows and the final total).
            "current_balance": current_balance,
            "edit_payment": edit_payment,
            "edit_form": edit_form,
            "can_manage_payments": request.user.role == User.Role.SUPER_ADMIN,
            "edit_opening": edit_opening,
            "opening_form": opening_form,
        },
    )


@login_required
@require_POST
def customer_opening_balance_edit(request, pk):
    """Atomically edit the carried-forward balance and preserve its history."""
    customer = get_object_or_404(_customers(), pk=pk)
    form = OpeningBalanceEditForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Opening balance not saved: {form.errors.as_text()}")
        return redirect("core:customer_ledger", pk=customer.pk)

    data = form.cleaned_data
    with transaction.atomic():
        customer = Customer.objects.select_for_update().get(pk=customer.pk)
        entries = _ledger_rows(customer)
        opening_row = next((row for row in entries if row.get("is_opening")), None)
        if opening_row is None:
            messages.error(request, "This customer has no opening balance to edit.")
            return redirect("core:customer_ledger", pk=customer.pk)

        original_amount = (
            opening_row["sale"]
            if opening_row["sale"] is not None
            else -(opening_row["credit"] or ZERO)
        )
        original_date = opening_row["date"]
        new_amount = data["amount"]
        movement_total = sum(
            ((row["sale"] or ZERO) - (row["credit"] or ZERO)
             for row in entries if not row.get("is_opening")),
            ZERO,
        )
        new_final_balance = new_amount + movement_total
        customer.opening_balance = new_amount
        customer.opening_balance_date = data["opening_date"]
        customer.balance = -new_final_balance
        customer.save(update_fields=["opening_balance", "opening_balance_date", "balance"])
        CustomerOpeningBalanceEditAudit.objects.create(
            customer=customer,
            original_date=original_date,
            original_amount=original_amount,
            new_date=data["opening_date"],
            new_amount=new_amount,
            reason=data["reason"],
            edited_by=request.user,
        )

    messages.success(request, "Opening balance updated and the ledger recalculated.")
    return redirect("core:customer_ledger", pk=customer.pk)


def _payment_customer_id(payment):
    if payment.bill_id:
        return payment.bill.customer_id
    if payment.supplier_bill_id:
        return payment.supplier_bill.supplier_id
    return payment.customer_id


def _payment_is_outgoing(payment):
    if payment.supplier_bill_id:
        return True
    return bool(
        not payment.bill_id
        and not payment.settlement_id
        and payment.customer_id
        and payment.customer.is_supplier
    )


def _payment_drawer_entries(payment):
    """Return linked drawer rows, safely linking uniquely identifiable legacy rows."""
    entries = list(payment.drawer_entries.select_for_update())
    if entries or payment.method != Payment.Method.CASH:
        return entries

    outgoing = _payment_is_outgoing(payment)
    if outgoing and payment.account:
        return entries

    if payment.bill_id:
        bill = payment.bill
        label = f"Bill #{bill.bill_number or bill.pk}"
        scope = {"bill_id": bill.pk}
        cash_reason = f"{label} cash"
        transfer_reason = f"{label} cash to {payment.get_account_display()}"
        cash_type = CashDrawer.TxnType.IN
    elif payment.supplier_bill_id:
        label = f"Supplier Bill #{payment.supplier_bill_id}"
        scope = {"supplier_bill_id": payment.supplier_bill_id}
        cash_reason = f"{label} cash"
        cash_type = CashDrawer.TxnType.OUT
        transfer_reason = None
    elif payment.customer_id:
        label = (
            f"Supplier settlement · {payment.customer.name}"
            if outgoing
            else f"Settlement · {payment.customer.name}"
        )
        scope = {"bill__isnull": True, "supplier_bill__isnull": True}
        cash_reason = f"{label} cash"
        cash_type = CashDrawer.TxnType.OUT if outgoing else CashDrawer.TxnType.IN
        transfer_reason = f"{label} cash to {payment.get_account_display()}"
    else:
        return entries

    expected = [(cash_type, cash_reason)]
    if payment.account and transfer_reason:
        expected.append((CashDrawer.TxnType.TRANSFER, transfer_reason))

    for txn_type, reason in expected:
        matches = CashDrawer.all_objects.select_for_update().filter(
            payment__isnull=True,
            amount=payment.amount,
            txn_type=txn_type,
            reason=reason,
            **scope,
        )
        count = matches.count()
        if count > 1:
            raise BillError(
                "Matching legacy cash-drawer rows are ambiguous; reconcile them before "
                "changing this payment."
            )
        if count == 1:
            entry = matches.get()
            entry.payment = payment
            entry.save(update_fields=["payment"])
            entries.append(entry)
    return entries


@require_POST
@super_admin_required
def customer_payment_edit(request, pk, payment_pk):
    """Correct a payment and all of its accounting records atomically."""
    customer = get_object_or_404(_customers(), pk=pk)
    form = PaymentEditForm(request.POST)
    payment = get_object_or_404(
        Payment.objects.select_related(
            "bill", "bill__customer", "supplier_bill", "supplier_bill__supplier", "customer"
        ),
        pk=payment_pk,
    )
    if _payment_customer_id(payment) != customer.pk:
        messages.error(request, "That payment does not belong to this account.")
        return redirect("core:customer_ledger", pk=customer.pk)
    if payment.settlement_id:
        return redirect("core:customer_settlement_edit", pk=payment.settlement_id)
    if payment.cheques.filter(
        status__in=[Cheque.Status.BOUNCED, Cheque.Status.HELD]
    ).exists():
        messages.error(
            request,
            "A returned or held cheque cannot be edited here; correct its settlement instead.",
        )
        return redirect("core:customer_ledger", pk=customer.pk)
    if not form.is_valid():
        messages.error(request, f"Payment not saved: {form.errors.as_text()}")
        return redirect("core:customer_ledger", pk=customer.pk)

    data = form.cleaned_data
    new_date, new_amount = data["paid_date"], data["amount"]
    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related(
            "bill", "bill__customer", "supplier_bill", "supplier_bill__supplier", "customer"
        ).get(pk=payment.pk, is_voided=False)
        drawer_entries = _payment_drawer_entries(payment)
        outgoing = _payment_is_outgoing(payment)
        original_date = timezone.localtime(payment.paid_at).date()
        original_amount = payment.amount
        delta = new_amount - original_amount
        if delta:
            Customer.objects.filter(pk=customer.pk).update(
                balance=F("balance") + (-delta if outgoing else delta)
            )
            if payment.bill_id:
                Bill.objects.filter(pk=payment.bill_id).update(
                    paid_amount=F("paid_amount") + delta,
                    balance_change=F("balance_change") + delta,
                )
            elif payment.supplier_bill_id:
                SupplierBill.objects.filter(pk=payment.supplier_bill_id).update(
                    paid_amount=F("paid_amount") + delta
                )

        payment.paid_at = timezone.localtime(payment.paid_at).replace(
            year=new_date.year, month=new_date.month, day=new_date.day
        )
        payment.amount = new_amount
        payment.save(update_fields=["amount", "paid_at"])
        payment.cheques.update(amount=new_amount, received_date=new_date)
        for entry in drawer_entries:
            entry.amount = new_amount
            entry.txn_date = new_date
            entry.save(update_fields=["amount", "txn_date"])
        payment.transfers.update(amount=new_amount, transferred_at=payment.paid_at)
        if payment.bill_id:
            payment.bill.refresh_from_db()
            _refresh_bill_status(payment.bill)
        elif payment.supplier_bill_id:
            payment.supplier_bill.refresh_from_db()
            _refresh_supplier_bill_status(payment.supplier_bill)
        PaymentEditAudit.objects.create(
            payment=payment,
            original_date=original_date,
            original_amount=original_amount,
            new_date=new_date,
            new_amount=new_amount,
            reason=data["reason"],
            edited_by=request.user,
        )

    messages.success(
        request,
        "Payment updated; the account balance, bill status, drawer and ledger were synchronized.",
    )
    return redirect("core:customer_ledger", pk=customer.pk)


@require_POST
@super_admin_required
def customer_payment_delete(request, pk, payment_pk):
    """Void one payment without erasing its accounting history."""
    customer = get_object_or_404(_customers(), pk=pk)
    payment = get_object_or_404(
        Payment.objects.select_related(
            "bill", "bill__customer", "supplier_bill", "supplier_bill__supplier", "customer"
        ),
        pk=payment_pk,
    )
    if _payment_customer_id(payment) != customer.pk:
        messages.error(request, "That payment does not belong to this account.")
        return redirect("core:customer_ledger", pk=customer.pk)
    if payment.settlement_id:
        messages.error(
            request,
            "This receipt is part of a customer settlement; cancel the settlement instead.",
        )
        return redirect("core:customer_settlement_detail", pk=payment.settlement_id)
    if payment.cheques.filter(status=Cheque.Status.DEPOSITED).exists():
        messages.error(
            request,
            "A deposited cheque cannot be deleted because it has been lodged with the bank.",
        )
        return redirect("core:customer_ledger", pk=customer.pk)

    reason = request.POST.get("reason", "").strip()
    if not reason or len(reason) > 500:
        messages.error(request, "Enter a reason (up to 500 characters) to void this payment.")
        return redirect("core:customer_ledger", pk=customer.pk)

    with transaction.atomic():
        payment = Payment.objects.select_for_update().select_related(
            "bill", "bill__customer", "supplier_bill", "supplier_bill__supplier", "customer"
        ).get(pk=payment.pk, is_voided=False)
        Customer.objects.select_for_update().get(pk=customer.pk)
        _payment_drawer_entries(payment)
        cheques = list(Cheque.all_objects.select_for_update().filter(payment=payment))
        outgoing = _payment_is_outgoing(payment)
        if cheques:
            balance_effect = sum(
                (_cheque_balance_effect(cheque, cheque.status, cheque.amount) for cheque in cheques),
                ZERO,
            )
        else:
            balance_effect = -payment.amount if outgoing else payment.amount

        Customer.objects.filter(pk=customer.pk).update(
            balance=F("balance") - balance_effect
        )
        if payment.bill_id:
            Bill.objects.filter(pk=payment.bill_id).update(
                paid_amount=F("paid_amount") - payment.amount,
                balance_change=F("balance_change") - balance_effect,
            )
            payment.bill.refresh_from_db()
            _refresh_bill_status(payment.bill)
        elif payment.supplier_bill_id:
            paid_effect = (
                sum(
                    (_cheque_credit(cheque.status, cheque.amount) for cheque in cheques),
                    ZERO,
                )
                if cheques
                else payment.amount
            )
            SupplierBill.objects.filter(pk=payment.supplier_bill_id).update(
                paid_amount=F("paid_amount") - paid_effect
            )
            discount = SupplierBillPaymentDiscount.objects.select_for_update().filter(
                payment=payment, reversed_at__isnull=True
            ).first()
            if discount:
                SupplierBill.objects.filter(pk=payment.supplier_bill_id).update(
                    payment_discount_amount=F("payment_discount_amount") - discount.amount
                )
                Customer.objects.filter(pk=customer.pk).update(
                    balance=F("balance") + discount.amount
                )
                discount.reversed_at = timezone.now()
                discount.reversed_by = request.user
                discount.reversal_reason = reason
                discount.save(
                    update_fields=[
                        "reversed_at",
                        "reversed_by",
                        "reversal_reason",
                    ]
                )
            payment.supplier_bill.refresh_from_db()
            _refresh_supplier_bill_status(payment.supplier_bill)

        PaymentVoidAudit.objects.create(
            payment=payment,
            payment_reference=payment.pk,
            method=payment.method,
            amount=payment.amount,
            paid_date=timezone.localtime(payment.paid_at).date(),
            reason=reason,
            voided_by=request.user,
        )
        payment.is_voided = True
        payment.save(update_fields=["is_voided"])

    messages.success(
        request,
        "Payment voided; its active balance, bill, drawer and ledger entries were reversed.",
    )
    return redirect("core:customer_ledger", pk=customer.pk)


@require_POST
@task_permission_required
def customer_delete(request, pk):
    customer = get_object_or_404(_customers(), pk=pk)
    name = customer.name

    blockers = _delete_blockers(customer)
    if blockers:
        # Bills, supplier bills and cheques all PROTECT their customer, so
        # anything with trading history stays put. Say what is holding it
        # rather than letting the delete fail at the database.
        messages.error(
            request,
            f"Cannot delete '{name}' — it still has {blockers}. "
            f"Deactivate it instead to hide it from new bills.",
        )
        return redirect("core:customer_list")

    try:
        customer.delete()
    except ProtectedError:
        # Belt and braces: a PROTECTed relation added later lands here rather
        # than as a 500.
        messages.error(
            request,
            f"Cannot delete '{name}' — other records still reference it. "
            f"Deactivate it instead.",
        )
    else:
        messages.success(request, f"Customer '{name}' was deleted.")

    return redirect("core:customer_list")


# -------------------------------------------------------------------- bills
# Bill creation is one page: picking a customer pulls their own prices over
# AJAX, so nothing reloads between steps.


def _qty_text(value):
    """Stock as the product list prints it: up to 3 dp, no trailing zeros."""
    text = f"{value:.3f}".rstrip("0").rstrip(".")
    return text or "0"


#: What the walk-in holding account is called when it is first created. Only a
#: starting name — the account is found by its flag, so renaming it is safe.
WALK_IN_ACCOUNT_NAME = "Walk-in Customer"


def _walk_in_customer():
    """The one account every walk-in bill hangs off, made on first use.

    Created with no credit limit: a walk-in is a counter sale, and nobody is
    extending credit to a name on a slip.
    """
    customer = Customer.objects.filter(is_walk_in_account=True).order_by("pk").first()
    if customer is not None:
        return customer
    return Customer.objects.create(
        name=WALK_IN_ACCOUNT_NAME,
        is_walk_in_account=True,
        is_supplier=False,
        is_active=True,
        credit_limit=ZERO,
    )


def _billable_customers():
    """Who a bill may be made out to, priced against their current balance.

    Suppliers *are* offered: a party we buy from may also buy from us, and
    the ledger already tracks the net through Customer.balance — a supplier
    bill moves balance one way (they gave us goods, we owe them), a sales
    bill moves it the other (we gave them goods, they owe us).

    Inactive accounts and the walk-in holding account are still excluded —
    walk-in is reached by the Walk-in toggle, and offering it here would let
    a bill be booked to the holding account without a name.
    """
    return list(
        Customer.objects.filter(is_active=True, is_walk_in_account=False)
    )


def _bill_form_context(request, customers):
    """What both bill pages need to draw the form."""
    return {
        "customers": customers,
        "today": timezone.localdate(),
        # The page prices a walk-in against the holding account, which has no
        # CustomerPrice rows — so the endpoint quotes it default prices. Created
        # on first sight of a bill form rather than on first walk-in sale, so
        # the page always has an id to ask about.
        "walk_in_customer_id": _walk_in_customer().pk,
        # Tabs over the product grid. Driven off the table rather than a fixed
        # list, because categories are operator-managed — a hardcoded tab would
        # be wrong the first time one is added or renamed.
        "categories": Category.objects.all(),
        # Straight off the models, so the radio values and account codes the
        # page posts are the ones the save step will store. The legacy
        # "partial" (cash + cheque, full amount) type is left off — it has
        # been split into PARTIAL_CASH and PARTIAL_CHEQUE. The save step
        # still accepts it for editing bills written before the split.
        "payment_types": [
            (value, label)
            for value, label in Bill.PaymentType.choices
            if value != Bill.PaymentType.PARTIAL
        ],
        "account_choices": CASH_ACCOUNT_CHOICES,
    }


@login_required
def bill_create(request):
    customers = _billable_customers()
    for customer in customers:
        # A new bill prices against the balance as it stands. The edit page
        # sets this differently, which is the only difference between them.
        customer.balance_for_bill = customer.balance

    context = _bill_form_context(request, customers)
    context.update(
        {
            "save_url": reverse("core:bill_save"),
            "is_edit": False,
        }
    )
    return render(request, "core/bill_create.html", context)


@require_GET
@login_required
def bill_products(request, customer_id):
    """What this customer can be billed for, at their own price.

    Feeds the product grid. Inactive products are left out entirely — they
    cannot go on a bill. Out-of-stock ones are reported with qty 0 and drawn as
    dimmed, unsellable cards: the biller looking for a product is better told it
    exists and is finished than left to wonder whether it was ever set up. The
    save step refuses them regardless of what the page allows.

    ?bill=<id> asks the same question for an edit, where the bill's own lines
    have already taken their stock. Those quantities are added back and the
    products kept in the list however low they have run, otherwise a bill that
    cleared the shelf could never be edited.
    """
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None:
        return JsonResponse({"error": "That customer no longer exists."}, status=404)

    editing = request.GET.get("bill", "").strip()
    held = {}
    if editing.isdigit():
        held = {
            item.product_id: item.qty
            for item in BillItem.objects.filter(bill_id=int(editing))
        }

    # One query for this customer's overrides, then one for the products. The
    # alternative is a CustomerPrice lookup per row.
    #
    # order_by() clears CustomerPrice.Meta.ordering, which sorts by customer
    # and product name and so drags both tables into a join this lookup has no
    # use for — the rows land in a dict either way.
    overrides = dict(
        CustomerPrice.objects.filter(customer=customer)
        .order_by()
        .values_list("product_id", "unit_price")
    )

    sellable = Product.objects.filter(
        Q(is_active=True) | Q(pk__in=list(held))
    ).select_related("category")

    threshold = Decimal(str(settings.LOW_STOCK_THRESHOLD))

    products = []
    for product in sellable:
        override = overrides.get(product.pk)
        unit_price = product.default_price if override is None else override
        # Stock this bill is already holding is stock this bill may still use.
        available = product.qty + held.get(product.pk, ZERO)
        products.append(
            {
                "id": product.pk,
                "name": product.name,
                "size": product.size,
                "qty": _qty_text(available),
                # Numeric copy so the JS does not have to re-parse for the
                # live "Available: N" reflection — the string is kept for the
                # existing "N in stock" label.
                "qty_number": float(available),
                "unit_price": f"{unit_price:.2f}",
                "has_custom_price": override is not None,
                # Server-computed flags so every UI reads off the same
                # threshold. Zero and negative are both "out of stock"; the
                # card refuses selection either way.
                "is_out_of_stock": available <= ZERO,
                "is_low_stock": ZERO < available <= threshold,
                # Drives the category tabs over the grid. The id is what the
                # tabs match on — names are operator-entered and change.
                "category_id": product.category_id,
                "category": product.category.name,
            }
        )

    # Wrapped now: the array is joined by the low-stock threshold, so both the
    # client-side card grid and the item-panel oversell warning read from one
    # response instead of the JS having to know the setting a second way.
    return JsonResponse(
        {
            "products": products,
            "low_stock_threshold": float(threshold),
        }
    )


class BillError(Exception):
    """A reason to roll the save back, worded for the biller."""


def _decimal(raw, label, places):
    """Parse one money or quantity figure off the payload."""
    text = str(raw if raw is not None else "").strip()
    if text == "":
        raise BillError(f"{label} is required.")
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise BillError(f"{label} must be a number.")
    if not value.is_finite():
        raise BillError(f"{label} must be a number.")
    if value < 0:
        raise BillError(f"{label} cannot be negative.")

    step = Decimal("0.01") if places == 2 else Decimal("0.001")
    return value.quantize(step, rounding=ROUND_HALF_UP)


def _read_bill_date(raw):
    """The date a new bill is billed on, off the payload.

    Required — the picker no longer pre-fills today, so a blank here means the
    biller never chose one rather than that today was intended. A future date
    is refused: the goods have not left the yard yet, and a bill dated forward
    would sit ahead of the running balance in every ledger it appears in.
    """
    text = str(raw if raw is not None else "").strip()
    if text == "":
        raise BillError("Bill date is required.")

    parsed = _parse_date(text)
    if parsed is None:
        raise BillError("That bill date isn't a real date.")
    if parsed > timezone.localdate():
        raise BillError("A bill can't be dated in the future.")
    return parsed


def _read_payment_date(raw):
    selected = _parse_date(str(raw or "").strip())
    if selected is None:
        raise BillError("Select a valid payment date.")
    if selected > timezone.localdate():
        raise BillError("A payment date cannot be in the future.")
    return selected


def _optional_decimal(raw, label):
    """Blank means nothing was tendered on this leg, not zero-as-an-error."""
    if raw is None or str(raw).strip() == "":
        return ZERO
    return _decimal(raw, label, 2)


def _round_to_whole(amount):
    """Round a money amount to the nearest whole number, half up.

    500.50 -> 501, 25.75 -> 26, 100.49 -> 100, 250.00 -> 250. Quantized back
    to two decimal places afterwards so it keeps the same shape as every
    other money field (Decimal("501.00"), not Decimal("501")).
    """
    return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP).quantize(Decimal("0.01"))


def _read_cheque(raw):
    """Validate one cheque row and return the tidy dict for it. Raises
    BillError with a row-scoped message if any required field is missing —
    the caller adds "Cheque N: " so the biller knows which row went wrong.
    """
    raw = raw or {}

    amount = _decimal(raw.get("amount"), "amount", 2)
    if amount <= ZERO:
        raise BillError("amount must be above 0.")

    cheque_no = str(raw.get("cheque_no") or "").strip()
    bank_name = str(raw.get("bank_name") or "").strip()
    if not cheque_no:
        raise BillError("number is required.")
    if not bank_name:
        raise BillError("bank name is required.")

    received = _parse_date(raw.get("received_date"))
    maturity = _parse_date(raw.get("maturity_date"))
    if received is None:
        raise BillError("received date is required.")
    if maturity is None:
        raise BillError("maturity date is required.")
    if maturity < received:
        raise BillError("maturity date cannot be before the received date.")

    return {
        "cheque_no": cheque_no,
        "bank_name": bank_name,
        "branch": str(raw.get("branch") or "").strip(),
        "acc_no": str(raw.get("acc_no") or "").strip(),
        "amount": amount,
        "received_date": received,
        "maturity_date": maturity,
    }


def _read_cheques(raw_list):
    """Validate an array of cheque rows and return (cheques, total).

    Every cheque type takes at least one row, so a missing or empty list is
    refused. Row errors are prefixed with "Cheque N: " so a biller with five
    rows on screen knows which one to fix.
    """
    if not isinstance(raw_list, list) or not raw_list:
        raise BillError("Add at least one cheque.")

    cheques = []
    total = ZERO
    for index, raw in enumerate(raw_list, start=1):
        try:
            cheque = _read_cheque(raw)
        except BillError as exc:
            raise BillError(f"Cheque {index}: {exc}")
        cheques.append(cheque)
        total += cheque["amount"]
    return cheques, total


def _read_cash_account(raw):
    """Where cash on this leg should end up: physical drawer (blank), or one
    of the named accounts. Invalid strings are refused rather than silently
    kept as physical.
    """
    accounts = {value for value, _ in Payment.Account.choices}
    account = str(raw or "").strip()
    if account and account not in accounts:
        raise BillError("Choose a valid account.")
    return account


def _read_payment(raw, total, customer):
    """Re-derive every payment leg from the payload.

    The page validates all of this already; none of that is evidence, so it
    is all recomputed here from the customer's stored balance.

    `total` is what the bill comes to — goods plus delivery, less any
    discount — not the subtotal of the lines. Collecting against the subtotal
    would ask the customer for the delivery they are not paying and refuse
    them the discount they were given.

    Six payment types are recognised. Two — PARTIAL_CASH and PARTIAL_CHEQUE —
    intentionally leave money outstanding without going through Pay Later's
    credit-limit gate: they are how a bill collects some money now and puts
    the rest on account.
    """
    raw = raw or {}
    kind = str(raw.get("type") or "").strip()
    valid = {value for value, _ in Bill.PaymentType.choices}
    if kind not in valid:
        raise BillError("Choose a payment type.")

    parts = {
        "type": kind,
        "cash": ZERO,
        "cash_account": "",
        # Multi-cheque: an array of dicts as returned by _read_cheque, or [].
        "cheques": [],
    }

    # target is what the customer needs to hand over to settle everything:
    # this bill plus any debt, less any credit. Full-payment types collect it
    # or more; partial types collect less than it; Pay Later collects none.
    target = (total - customer.balance).quantize(Decimal("0.01"))

    # Anything handed over above target is not refused: the customer is paying
    # ahead, and the excess lands on their balance as credit the next bill
    # prices against. balance_change = paid - total carries it there on its
    # own, so there is nothing to do here but let the figure through — see
    # _write_bill. Only the full types take it. A partial that reached target
    # isn't partial, and a mixed one is a split of an exact figure.
    if kind == Bill.PaymentType.FULL_CASH:
        parts["cash"] = _decimal(raw.get("cash"), "Amount received", 2)
        parts["cash_account"] = _read_cash_account(raw.get("account"))
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        if parts["cash"] < target:
            raise BillError(
                f"Payment must be at least {target:.2f} — got {parts['cash']:.2f}. "
                f"Use Partial Cash to collect less."
            )

    elif kind == Bill.PaymentType.FULL_CHEQUE:
        cheques, cheque_total = _read_cheques(raw.get("cheques"))
        parts["cheques"] = cheques
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        if cheque_total < target:
            raise BillError(
                f"Cheques must total at least {target:.2f} — got {cheque_total:.2f}. "
                f"Use Partial Cheque to collect less."
            )

    elif kind == Bill.PaymentType.PARTIAL_CASH:
        parts["cash"] = _decimal(raw.get("cash"), "Cash amount", 2)
        parts["cash_account"] = _read_cash_account(raw.get("account"))
        if parts["cash"] <= ZERO:
            raise BillError("Cash amount must be above 0.")
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        if parts["cash"] >= target:
            raise BillError(
                f"Partial Cash must be less than {target:.2f}. Use Full Cash to pay the whole bill."
            )

    elif kind == Bill.PaymentType.PARTIAL_CHEQUE:
        cheques, cheque_total = _read_cheques(raw.get("cheques"))
        parts["cheques"] = cheques
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        if cheque_total >= target:
            raise BillError(
                f"Partial Cheque total must be less than {target:.2f}. Use Full Cheque to pay the whole bill."
            )

    elif kind == Bill.PaymentType.MIXED:
        parts["cash"] = _optional_decimal(raw.get("cash"), "Cash amount")
        parts["cash_account"] = _read_cash_account(raw.get("account"))
        cheques, cheque_total = _read_cheques(raw.get("cheques"))
        parts["cheques"] = cheques
        if parts["cash"] <= ZERO:
            raise BillError("Mixed payment needs a cash amount above 0.")
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        combined = parts["cash"] + cheque_total
        if combined != target:
            raise BillError(
                f"Cash + cheques must total {target:.2f} — got {combined:.2f}."
            )

    elif kind == Bill.PaymentType.PAY_LATER:
        pass  # No inputs; credit limit is judged separately.

    elif kind == Bill.PaymentType.PARTIAL:
        # Legacy shape: cash + one cheque, together settling the full amount.
        # Kept only because a bill saved before the split may be re-saved by
        # editing — the page doesn't offer this type any more.
        parts["cash"] = _decimal(raw.get("cash"), "Cash amount", 2)
        cheque = _read_cheque(raw.get("cheque"))
        parts["cheques"] = [cheque]
        if target <= ZERO:
            raise BillError("Nothing to collect — the credit covers this bill. Use Pay Later.")
        combined = parts["cash"] + cheque["amount"]
        if combined != target:
            raise BillError(f"Payment must total {target:.2f} — got {combined:.2f}.")

    cheque_total = sum((c["amount"] for c in parts["cheques"]), ZERO)
    parts["paid"] = ZERO if kind == Bill.PaymentType.PAY_LATER else (parts["cash"] + cheque_total)
    return parts


def _read_walkin_payment(raw, total):
    """The only payment a walk-in sale can take: cash, for the exact total.

    There is no account behind a walk-in bill, so nothing can be left
    outstanding and nothing can be settled by cheque or transfer against a
    balance that does not exist — full cash, in full, is the one shape that
    works. Enforced here regardless of what the page already restricts it to,
    since the page's restriction is a courtesy and not a control.
    """
    raw = raw or {}
    kind = str(raw.get("type") or "").strip()
    if kind != Bill.PaymentType.FULL_CASH:
        raise BillError("A walk-in sale can only be paid by full cash.")

    cash = _decimal(raw.get("cash"), "Amount received", 2)

    target = total.quantize(Decimal("0.01"))
    if cash != target:
        raise BillError(f"Payment must total {target:.2f} — got {cash:.2f}.")

    # A walk-in's cash always lands in the physical drawer. Any account the
    # page might have sent is deliberately ignored: banking it to a named
    # account on the spot would record the same money in and straight back out
    # (net zero in the drawer), and the whole point of a walk-in cash sale is
    # that the notes are sitting in the till. Forcing an empty account here
    # guarantees the sale shows up as a single cash-in row in the drawer.
    return {
        "type": kind,
        "cash": cash,
        "cash_account": "",
        "cheques": [],
        "paid": cash,
        "credit_override": False,
    }


def _check_credit_limit(customer, total, parts, user):
    """Only Pay Later can leave money outstanding; every other type is held to
    the full amount, so it lands the balance on zero.

    Measured against the bill's total rather than its subtotal: what the
    customer ends up owing is what the bill came to.
    """
    if parts["type"] != Bill.PaymentType.PAY_LATER:
        return

    after = customer.balance - total
    owed = -after if after < ZERO else ZERO
    if owed <= customer.credit_limit:
        return

    # The page hides the override from managers, which is a courtesy, not a
    # control: the flag arrives from the browser and is only worth what this
    # check makes it worth.
    if not _is_super_admin(user):
        raise BillError(
            f"This bill leaves {owed:.2f} outstanding, past the "
            f"{customer.credit_limit:.2f} credit limit. A super admin has to approve it."
        )
    if not parts.get("credit_override"):
        raise BillError(
            f"This bill leaves {owed:.2f} outstanding, past the "
            f"{customer.credit_limit:.2f} credit limit, and needs an override."
        )


def _record_payments(bill, customer, parts, when=None, paid_on=None):
    """Payment rows, and the paper trail each one leaves behind.

    One Payment for the cash leg (if any). One Payment plus one Cheque per
    cheque row on the bill.

    If `bill` is None, this is a *detached* settlement — a payment against a
    customer's account with no specific bill behind it (typically an opening
    balance). In that case Payment.bill is left NULL and Payment.customer is
    set instead; CashDrawer and Cheque rows are still written, dated by
    `when` (defaulting to today) and labelled by the customer's name.

    `when` is the date the operator is booking the money on — the bill's
    date for a bill-attached call, or the settlement date for a detached
    one. Kept explicit so a corrective settlement on last month's date
    lands in last month's cash drawer, not today's.

    `paid_on` supplies the actual receipt date for cash in every entry flow.
    Cheques use their individually selected received dates.
    """
    receipt_date = paid_on or when or timezone.localdate()
    now = timezone.localtime().replace(year=receipt_date.year, month=receipt_date.month, day=receipt_date.day)
    when = receipt_date

    # A short label used on CashDrawer.reason so a drawer entry can be read
    # back without joining anything. bill.bill_number, not bill.pk: that's the
    # number searchable/shown everywhere else a bill is referenced.
    if bill is not None:
        source_label = f"Bill #{bill.bill_number or bill.pk}"
    else:
        who = customer.name if customer is not None else "settlement"
        source_label = f"Settlement · {who}"

    if parts["cash"] > ZERO:
        payment = Payment.objects.create(
            bill=bill,
            customer=customer if bill is None else None,
            method=Payment.Method.CASH,
            amount=parts["cash"],
            account=parts["cash_account"],
            paid_at=now,
        )
        if parts["cash_account"]:
            CashTransfer.objects.create(
                payment=payment,
                to_account=parts["cash_account"],
                amount=parts["cash"],
                transferred_at=now,
            )
            # Both legs, deliberately. The cash reached the drawer and then
            # left it for the bank; writing only the transfer would take the
            # drawer down by money it never held.
            CashDrawer.objects.create(
                txn_date=when,
                txn_type=CashDrawer.TxnType.IN,
                amount=parts["cash"],
                reason=f"{source_label} cash",
                bill=bill,
                payment=payment,
            )
            CashDrawer.objects.create(
                txn_date=when,
                txn_type=CashDrawer.TxnType.TRANSFER,
                amount=parts["cash"],
                reason=f"{source_label} cash to {payment.get_account_display()}",
                bill=bill,
                payment=payment,
            )
        else:
            CashDrawer.objects.create(
                txn_date=when,
                txn_type=CashDrawer.TxnType.IN,
                amount=parts["cash"],
                reason=f"{source_label} cash",
                bill=bill,
                payment=payment,
            )

    for cheque in parts["cheques"]:
        payment = Payment.objects.create(
            bill=bill,
            customer=customer if bill is None else None,
            method=Payment.Method.CHEQUE,
            amount=cheque["amount"],
            paid_at=timezone.localtime().replace(year=cheque["received_date"].year, month=cheque["received_date"].month, day=cheque["received_date"].day),
        )
        Cheque.objects.create(
            payment=payment,
            bill=bill,
            customer=customer,
            cheque_no=cheque["cheque_no"],
            bank_name=cheque["bank_name"],
            branch=cheque["branch"],
            acc_no=cheque["acc_no"],
            amount=cheque["amount"],
            received_date=cheque["received_date"],
            maturity_date=cheque["maturity_date"],
        )


def _reverse_bill(bill):
    """Undo everything a bill did, leaving it an empty header.

    Shared by edit and delete: an edit is this followed by a fresh write, and a
    delete is this followed by dropping the header. Must run inside a
    transaction — half a reversal is worse than none.
    """
    # OversaleRecord rows: pure audit trail, never touched Product.qty (see
    # _write_bill), so nothing to undo here beyond deleting this bill's own.
    OversaleRecord.objects.filter(bill=bill).delete()

    # Legacy auto-created Oversale production rows, from bills saved before
    # overselling started going negative instead of being auto-covered:
    # reverse the stock they added and delete them, so a bill that oversold
    # leaves no phantom production behind on its way out. Done before the
    # normal stock restore so both movements are undone in the same order
    # they were applied. New bills never create these (see _write_bill), so
    # this is a no-op for them.
    #
    # Exact match, not startswith: reason is always written as exactly this
    # string with nothing appended after the pk, and a prefix match would
    # also catch other bills whose pk starts with this one's digits (e.g.
    # reversing bill #27 wrongly matching a row written for bill #272).
    oversale = ProductionEntry.objects.filter(
        reason=OVERSALE_REASON_PREFIX + f" Bill #{bill.pk}"
    )
    for entry in oversale:
        Product.objects.filter(pk=entry.product_id).update(
            qty=F("qty") - entry.qty_produced
        )
    oversale.delete()

    # Stock next, off the rows about to be deleted.
    for item in bill.items.all():
        Product.objects.filter(pk=item.product_id).update(qty=F("qty") + item.qty)

    # new_balance = old_balance + balance_change on the way in, so taking the
    # same figure back out is the exact inverse.
    Customer.objects.filter(pk=bill.customer_id).update(
        balance=F("balance") - bill.balance_change
    )

    # CashDrawer.bill is SET_NULL, so these survive the bill as orphans that
    # still count toward the drawer balance. They have to go by hand.
    CashDrawer.objects.filter(bill=bill).delete()

    # Cheque and CashTransfer hang off Payment with CASCADE, so they go too.
    bill.payments.all().delete()
    bill.items.all().delete()


@transaction.atomic
def _save_bill(user, payload):
    """Write one bill and everything it touches, or nothing at all."""
    return _write_bill(Bill(), user, payload)


@transaction.atomic
def _update_bill(bill, user, payload, edit_date, edit_reason):
    """Rewrite a bill as if it had always said this, and record that it was.

    The reversal has to come first: the new lines are validated against stock
    and a balance that no longer carry this bill's own effects, so re-saving an
    unchanged bill is a no-op rather than a double charge.

    The audit note is written in the same transaction as the rewrite, so a bill
    that failed to save has no note claiming it did, and a bill that saved can
    never be missing the reason it changed.
    """
    previous_total = bill.total_amount
    _reverse_bill(bill)

    # Set before the write rather than saved after it: _write_bill saves the
    # header itself, so a second save() here would only be another round trip.
    bill.edit_date = edit_date
    bill.edit_reason = edit_reason
    bill = _write_bill(bill, user, payload)

    BillEditAudit.objects.create(
        bill=bill,
        edit_date=edit_date,
        reason=edit_reason,
        created_by=user,
        previous_total=previous_total,
        new_total=bill.total_amount,
    )
    return bill


def _write_bill(bill, user, payload):
    is_walk_in = bool(payload.get("is_walk_in"))
    walk_in_name = str(payload.get("walk_in_name") or "").strip()

    if is_walk_in:
        # No account behind a walk-in sale: Bill.customer is null exactly for
        # this, and walk_in_name is the only record of who bought the goods —
        # so it is required rather than decorative. Nothing here touches any
        # Customer row; a walk-in cannot move a balance that doesn't exist.
        if not walk_in_name:
            raise BillError("Enter the walk-in customer's name.")
        if len(walk_in_name) > 255:
            raise BillError("That walk-in name is too long.")
        customer = None
    else:
        walk_in_name = ""
        # Read fresh: on an edit the reversal above moved the balance with an
        # F() expression, which leaves any object already in memory stale.
        #
        # Suppliers *may* be billed too: a party we buy from may also buy from
        # us. The two flows meet on Customer.balance — a supplier bill moves
        # it up (we owe them), a sales bill moves it down (they owe us) — and
        # the ledger reads the net. See _billable_customers.
        customer = Customer.objects.filter(
            pk=payload.get("customer_id"), is_active=True
        ).first()
        if customer is None:
            raise BillError("That customer can't be billed.")

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise BillError("Add at least one product to the bill.")

    products = {
        product.pk: product
        for product in Product.objects.filter(
            pk__in=[raw.get("product_id") for raw in raw_lines if isinstance(raw, dict)],
            is_active=True,
        )
    }
    # A walk-in has no customer to have quoted it a price at all — every line
    # prices against the product's default, same as a regular customer with no
    # override of their own.
    quoted = (
        dict(
            CustomerPrice.objects.filter(customer=customer)
            .order_by()
            .values_list("product_id", "unit_price")
        )
        if customer is not None
        else {}
    )

    items = []
    subtotal = ZERO
    seen = set()
    for raw in raw_lines:
        if not isinstance(raw, dict):
            raise BillError(MALFORMED)

        product = products.get(raw.get("product_id"))
        if product is None:
            raise BillError("A product on this bill is no longer available.")
        if product.pk in seen:
            raise BillError(f"{product} is on the bill twice.")
        seen.add(product.pk)

        qty = _decimal(raw.get("qty"), "Quantity", 3)
        if qty <= ZERO:
            raise BillError(f"Quantity for {product} must be above 0.")
        unit_price = _decimal(raw.get("unit_price"), "Unit price", 2)

        # Recomputed here: a line total off the browser is a number the biller
        # could have typed.
        line_total = (qty * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        subtotal += line_total
        items.append(
            {
                "product": product,
                "qty": qty,
                "unit_price": unit_price,
                "line_total": line_total,
                "quoted": quoted.get(product.pk, product.default_price),
            }
        )

    if any(item["unit_price"] != item["quoted"] for item in items):
        if not user.has_erp_permission("pricing.edit"):
            raise BillError("You do not have permission to change product prices.")

    # Delivery is charged on top of the goods; the discount comes off the lot.
    # Both are optional, so a payload without them prices exactly as before.
    delivery_charge = _optional_decimal(payload.get("delivery_charge"), "Delivery charge")

    # Discount can be entered two ways. "percent" reads the value as a rate and
    # works out the money here — never trusting the amount the browser computed,
    # for the same reason line totals are recomputed above: a figure off the
    # page is a figure the biller could have typed. "amount" (the default, and
    # every legacy bill) reads the value as flat money.
    discount_type = str(payload.get("discount_type") or "amount").strip().lower()
    discount_reason = str(payload.get("discount_reason") or "").strip()[:255]
    discount_percent = ZERO

    if discount_type == "percent":
        discount_percent = _optional_decimal(
            payload.get("discount_percent"), "Discount percent"
        )
        if discount_percent > Decimal("100"):
            raise BillError("A percentage discount can't be more than 100%.")
        # Percentage comes off the goods subtotal, not the delivery — delivery
        # is a pass-through charge, not something the shop discounts. Rounded
        # to the cent so the stored amount and the printed one never disagree.
        discount_amount = (subtotal * discount_percent / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    else:
        discount_amount = _optional_decimal(payload.get("discount_amount"), "Discount")

    if discount_amount > ZERO and not discount_reason:
        # Money off a bill is the one figure on it that nothing else explains.
        raise BillError("Give a reason for the discount.")
    if discount_amount == ZERO:
        discount_reason = ""
        discount_percent = ZERO

    total = subtotal + delivery_charge - discount_amount
    if total < ZERO:
        raise BillError(
            f"The discount is more than the bill — {subtotal + delivery_charge:.2f} "
            f"including delivery, discounted by {discount_amount:.2f}."
        )

    # The bill is payable to the nearest whole rupee — a customer is never
    # asked to find the 50 cents. raw_total keeps the exact pre-rounding
    # figure around purely so the bill can show its working; round_off is
    # just the two subtracted (positive when it rounded up, negative when it
    # rounded down). Every payment, balance, and credit-limit check below
    # this point is measured against the rounded `total`, since that's what
    # actually gets collected.
    raw_total = total
    total = _round_to_whole(total)
    round_off = total - raw_total

    # Everything downstream prices against `total`, not the subtotal: the
    # payment collects what the bill actually comes to, and the credit limit
    # measures the debt it actually leaves.
    #
    # A walk-in takes a completely different path: there is no balance to
    # collect against or put debt on, so it is full cash for the exact total
    # rather than anything _read_payment or the credit limit would judge.
    if is_walk_in:
        parts = _read_walkin_payment(payload.get("payment"), total)
    else:
        parts = _read_payment(payload.get("payment"), total, customer)
        parts["credit_override"] = bool((payload.get("payment") or {}).get("credit_override"))
        _check_credit_limit(customer, total, parts, user)

    payment_date = _read_payment_date(payload.get("payment_date", timezone.localdate().isoformat())) if parts["cash"] > ZERO else timezone.localdate()

    paid = parts["paid"]
    if customer is not None and customer.balance > ZERO and not user.has_erp_permission("balances.use"):
        raise BillError("You do not have permission to use the customer's existing credit.")
    if parts["type"] in {Bill.PaymentType.PARTIAL, Bill.PaymentType.PARTIAL_CASH, Bill.PaymentType.PARTIAL_CHEQUE} and not user.has_erp_permission("billing.partial_payments"):
        raise BillError("You do not have permission to record partial payments.")
    if paid > ZERO and not user.has_erp_permission("payments.create"):
        raise BillError("You do not have permission to record customer payments.")
    if paid >= total:
        status = Bill.Status.PAID
    elif paid > ZERO:
        status = Bill.Status.PARTIAL
    else:
        status = Bill.Status.UNPAID

    # How this bill moves the balance. The sale is debt (balance down), the
    # payment settles debt (balance up), so the two net to paid - total. Adding
    # this to the balance is the whole update, which keeps
    # new_balance = old_balance + balance_change true — what the field is for.
    #
    # A walk-in never moves one: there is no customer behind it, and it is
    # always paid in full anyway, so the net would be zero even if there were.
    balance_change = ZERO if is_walk_in else paid - total

    # Snapshot of how much of the customer's positive balance (credit we owed
    # them) this bill absorbed. `customer` was fetched fresh above after any
    # reversal, so its `balance` here is the pre-bill figure — the same one
    # the payment target was measured against — which is what makes this
    # correct even on an edit.
    if not is_walk_in and customer.balance > ZERO:
        credit_applied = min(customer.balance, total)
    else:
        credit_applied = ZERO

    # 1. header. An edit keeps the date it was billed on — the goods left the
    # yard that day whatever gets corrected afterwards.
    bill.customer = customer
    if bill.pk is None:
        bill.bill_date = _read_bill_date(payload.get("bill_date"))
    bill.subtotal = subtotal
    bill.delivery_charge = delivery_charge
    bill.discount_amount = discount_amount
    bill.discount_percent = discount_percent
    bill.discount_reason = discount_reason
    bill.total_amount = total
    bill.raw_total_amount = raw_total
    bill.round_off_amount = round_off
    bill.paid_amount = paid
    bill.balance_change = balance_change
    bill.credit_applied = credit_applied
    bill.payment_type = parts["type"]
    bill.status = status
    bill.is_walk_in = is_walk_in
    bill.walk_in_name = walk_in_name
    bill.notes = str(payload.get("notes") or "").strip()
    bill.save()

    # 2. lines, and the stock they take with them.
    #
    # Overselling is allowed: a bill may take more than the shelf holds. When
    # that happens the shelf is simply debited the full sale qty and goes
    # negative — a negative Product.qty *is* the "N units short" figure. We
    # also log an OversaleRecord for the shortfall, purely for reporting: it
    # never touches Product.qty or ProductionEntry, so an oversold sale can
    # never be mistaken for real manufacture in the production totals. Real
    # production entered later adds to the shelf exactly as normal and brings
    # the balance back up. _reverse_bill deletes this bill's OversaleRecord
    # rows on edit/delete, same as it does every other line-level record.
    #
    # (Bills saved before this changed may still carry the old-style
    # auto-created "Oversale — Bill #N" ProductionEntry rows that covered the
    # shortfall and kept qty non-negative — those are left exactly as they
    # are; see the OVERSALE_REASON_PREFIX handling in _stock_events and
    # _reverse_bill.)
    for item in items:
        BillItem.objects.create(
            bill=bill,
            product=item["product"],
            qty=item["qty"],
            unit_price=item["unit_price"],
            line_total=item["line_total"],
        )

        # Fresh read: two tills billing at once may already have moved the
        # shelf since this bill was validated.
        current_qty = Product.objects.values_list("qty", flat=True).get(
            pk=item["product"].pk
        )
        if item["qty"] > current_qty:
            OversaleRecord.objects.create(
                bill=bill,
                product=item["product"],
                qty=item["qty"] - current_qty,
                oversale_date=bill.bill_date,
            )

        Product.objects.filter(pk=item["product"].pk).update(
            qty=F("qty") - item["qty"]
        )

    # 3. money. Payment/Cheque/CashDrawer rows don't need a customer — a
    # walk-in still hits the till and the drawer exactly like any other cash
    # sale, it just isn't collected against anyone's account.
    _record_payments(bill, customer, parts, paid_on=payment_date)

    # 4. balance. F() so a balance moved by another till in the meantime is
    # adjusted rather than overwritten. Skipped entirely for a walk-in: there
    # is no customer row to move, and balance_change is 0 regardless.
    if not is_walk_in:
        Customer.objects.filter(pk=customer.pk).update(balance=F("balance") + balance_change)

    # 5. prices the biller changed become this customer's price. Compared
    # against what was quoted, not against the browser's price_changed flag.
    # A walk-in has no customer to remember a price for, so nothing to write.
    if not is_walk_in:
        for item in items:
            if item["unit_price"] != item["quoted"]:
                CustomerPrice.objects.update_or_create(
                    customer=customer,
                    product=item["product"],
                    defaults={"unit_price": item["unit_price"]},
                )

    return bill


@require_POST
@login_required
def bill_save(request):
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)

    try:
        bill = _save_bill(request.user, payload)
    except BillError as exc:
        # _save_bill is atomic, so nothing it wrote survives this.
        return JsonResponse({"success": False, "error": str(exc)}, status=400)
    except Exception as exc:
        # Anything else — an IntegrityError from a stale DB schema, a bug in
        # this view — used to fall through to Django's 500 handler, which
        # answers with HTML. That leaves the biller with a generic "Could not
        # save the bill" because the browser can't parse the reply as JSON.
        # Report the exception's class and message so the biller can see what
        # actually broke; _save_bill is atomic, so nothing here survived it.
        import logging
        logging.exception("bill_save failed for user %s", request.user)
        return JsonResponse(
            {"success": False, "error": f"{type(exc).__name__}: {exc}"},
            status=500,
        )

    # If this bill was recalled from a held draft, retire the draft. Done
    # after _save_bill returns so a validation failure on the way in leaves
    # the draft alone — the biller can still recall it and try again.
    held_id = request.GET.get("held", "").strip()
    if held_id.isdigit():
        HeldBill.objects.filter(pk=int(held_id)).delete()

    who = bill.walk_in_name if bill.is_walk_in else bill.customer.name
    messages.success(request, f"Bill #{bill.bill_number or bill.pk} for {who} was saved.")
    return JsonResponse(
        {
            "success": True,
            "bill_id": bill.pk,
            "bill_number": bill.bill_number or bill.pk,
            "redirect": reverse("core:bill_detail", args=[bill.pk]),
        }
    )


@login_required
def bill_detail(request, pk):
    bill = get_object_or_404(_bills_with_counts(), pk=pk)

    # A walk-in has no customer behind it to have a balance at all — there is
    # nothing to recover here, and the template shows a plain "paid in full"
    # note instead of a balance breakdown.
    if bill.customer_id:
        balance_before = bill.customer.balance - bill.balance_change
        owed_now = -bill.customer.balance if bill.customer.balance < ZERO else ZERO
    else:
        balance_before = ZERO
        owed_now = ZERO

    import re
    items_qs = bill.items.select_related("product")
    items = []
    for item in items_qs:
        size_str = item.product.size or ""
        clean_name = item.product.name
        if size_str and clean_name.upper().startswith(size_str.upper()):
            clean_name = clean_name[len(size_str):].strip()
        clean_name = re.sub(r'\s*-\s*(SENOVKA|KRISHAN|SURESH)$', '', clean_name, flags=re.IGNORECASE).strip()
        item.clean_name = clean_name
        items.append(item)

    return render(
        request,
        "core/bill_detail.html",
        {
            "bill": bill,
            "reverses": json.dumps(_reversal_summary(bill)),
            "items": items,
            "payments": bill.payments.prefetch_related("cheques", "transfers"),
            # The bill records how it moved the balance, so the reading at the
            # time it was saved can be recovered without a full ledger replay.
            "balance_before": balance_before,
            # Templates can't take an absolute value, and a debt reads better
            # as a positive figure.
            "owed_now": owed_now,
        },
    )


@login_required
def bill_print(request, pk):
    """Formal A4 print-ready view of one bill.

    Renders a standalone HTML page with the current `BillingSettings` painted
    across the header and footer, the company logo top-left, and the items /
    totals / payments block below. The template auto-fires `window.print()` on
    load unless the URL carries `?noprint=1`, which is what the "Preview"
    button on the settings page uses to render without launching the print
    dialog.

    Not a PDF endpoint — the browser's print pipeline handles A4 sizing and
    lets the operator send it to whatever printer they have set up, which is
    the same story the bill_pdf endpoints tell for reports.
    """
    bill = get_object_or_404(
        Bill.objects.select_related("customer"), pk=pk
    )
    items = list(bill.items.select_related("product"))
    payments = list(bill.payments.prefetch_related("cheques", "transfers"))
    settings_row = BillingSettings.load()

    if bill.customer_id:
        balance_before = bill.customer.balance - bill.balance_change
    else:
        balance_before = ZERO

    return render(
        request,
        "core/bill_print.html",
        {
            "bill": bill,
            "items": items,
            "payments": payments,
            "billing": settings_row,
            "balance_before": balance_before,
            "auto_print": request.GET.get("noprint") != "1",
        },
    )


def _refresh_bill_status(bill):
    """Set `bill.status` from what has now been collected and settled.

    The same shape the bill-write path computes at save time, kept in one place
    so a follow-up payment or a settlement lands on the same status as if the
    bill had been written that way to begin with. A cancelled bill is left
    alone — payments against a cancelled bill would already have been refused
    upstream.
    """
    if bill.status == Bill.Status.CANCELLED:
        return
    covered = bill.paid_amount + bill.settled_amount
    if covered >= bill.total_amount:
        new_status = Bill.Status.PAID
    elif covered > ZERO:
        new_status = Bill.Status.PARTIAL
    else:
        new_status = Bill.Status.UNPAID
    if new_status != bill.status:
        Bill.objects.filter(pk=bill.pk).update(status=new_status)
        bill.status = new_status


@login_required
def bill_add_payment(request, pk):
    """Record one follow-up payment against a bill that still owes money.

    A Pay Later bill (or a Partial one) leaves an outstanding balance the
    customer still has to hand over. This view is that follow-up: pick cash or
    a single cheque, enter the amount, save. The plumbing is deliberately the
    same as the bill-write path — `_record_payments` writes the Payment / Cheque
    / CashDrawer / CashTransfer rows — so the drawer, the cheque list and the
    ledger see nothing they haven't seen before.

    Refused for:
      - walk-in bills: no customer to owe anything, and they are paid at the
        till by construction.
      - cancelled bills: nothing is owed on a cancelled sale.
      - bills already fully covered by payments and settlements.
    """
    bill = get_object_or_404(
        Bill.objects.select_related("customer"), pk=pk
    )

    if bill.is_walk_in or bill.customer_id is None:
        messages.error(
            request,
            "Walk-in bills are paid at the till and can't take a follow-up payment.",
        )
        return redirect("core:bill_detail", pk=pk)
    if bill.status == Bill.Status.CANCELLED:
        messages.error(request, "Cancelled bills can't take new payments.")
        return redirect("core:bill_detail", pk=pk)
    if bill.remaining_balance <= ZERO:
        messages.info(request, f"Bill #{bill.bill_number or bill.pk} is already settled.")
        return redirect("core:bill_detail", pk=pk)

    form = BillPaymentForm(request.POST or None, bill=bill)

    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        amount = data["amount"]
        if amount < bill.remaining_balance and not request.user.has_erp_permission("billing.partial_payments"):
            form.add_error("amount", "You do not have permission to record a partial payment.")
            return render(request, "core/bill_add_payment.html", {"form": form, "bill": bill})

        # Shape the payload _record_payments expects. Only one leg is ever
        # populated on this form — cash OR one cheque — so the other side is
        # an empty default.
        if data["method"] == Payment.Method.CASH:
            parts = {
                "cash": amount,
                "cash_account": data.get("cash_account") or "",
                "cheques": [],
            }
        else:
            parts = {
                "cash": ZERO,
                "cash_account": "",
                "cheques": [
                    {
                        "cheque_no": data["cheque_no"],
                        "bank_name": data["bank_name"],
                        "branch": data.get("branch") or "",
                        "acc_no": data.get("acc_no") or "",
                        "amount": amount,
                        "received_date": data["received_date"],
                        "maturity_date": data["maturity_date"],
                    }
                ],
            }

        with transaction.atomic():
            _record_payments(bill, bill.customer, parts, paid_on=data["payment_date"])

            # Two counters move by the same figure: the bill's paid_amount so
            # remaining_balance drops, and balance_change so the pre-edit
            # figure the bill stores stays a true summary of everything it has
            # ever moved. Customer.balance rises by `amount` — cash coming in
            # settles debt, which reads as a positive move in the balance
            # column.
            Bill.objects.filter(pk=bill.pk).update(
                paid_amount=F("paid_amount") + amount,
                balance_change=F("balance_change") + amount,
            )
            Customer.objects.filter(pk=bill.customer_id).update(
                balance=F("balance") + amount
            )

            # Read the fresh figures back and let the status helper decide.
            bill.refresh_from_db()
            _refresh_bill_status(bill)

        messages.success(
            request,
            f"Recorded {amount:,.2f} against Bill #{bill.bill_number or bill.pk}. "
            f"Remaining: {bill.remaining_balance:,.2f}.",
        )
        return redirect("core:bill_detail", pk=bill.pk)

    if request.method == "POST":
        messages.error(request, f"Payment not saved: {form.first_error()}")

    return render(
        request,
        "core/bill_add_payment.html",
        {
            "bill": bill,
            "form": form,
            "account_choices": CASH_ACCOUNT_CHOICES,
        },
    )


def _outstanding_bills_for(customer):
    """The customer's unpaid or partially paid bills, oldest first.

    Ordering is the settlement contract: cash and cheques both flow into
    these bills in this order. Cancelled bills are excluded — nothing is
    owed on a cancelled sale. Walk-in flag is irrelevant here because a
    customer-scoped settlement only makes sense for a real account anyway.
    """
    bills = (
        Bill.objects.filter(customer=customer)
        .exclude(status=Bill.Status.CANCELLED)
        .order_by("bill_date", "pk")
    )
    return [b for b in bills if b.remaining_balance > ZERO]



def _bills_with_counts():
    """Bills carrying what the delete modal has to describe."""
    return (
        Bill.objects.select_related("customer")
        .annotate(
            # distinct=True: without it these joins multiply each other's rows.
            item_count=Count("items", distinct=True),
            payment_count=Count("payments", distinct=True),
            drawer_count=Count("cash_drawer_entries", distinct=True),
        )
        # Spelled out even though it only repeats Bill.Meta.ordering: annotate()
        # groups, and Django drops Meta.ordering from a grouped query, leaving
        # no ORDER BY at all. Unordered is merely untidy when the whole list is
        # on one screen, but it is wrong once it is paginated — LIMIT/OFFSET
        # over an unordered read may hand the same bill to two pages and never
        # show another.
        .order_by("-bill_date", "-id")
    )


def _reversal_summary(bill):
    """Plain sentences for what undoing this bill puts back.

    Built here rather than in the modal so the warning and the reversal are
    read off the same numbers.
    """
    lines = []

    if bill.item_count:
        lines.append(
            f"{bill.item_count} line{'' if bill.item_count == 1 else 's'} "
            f"of stock returned"
        )

    if bill.balance_change:
        restored = bill.customer.balance - bill.balance_change
        lines.append(f"{bill.customer.name}'s balance returns to {restored:.2f}")

    if bill.payment_count:
        lines.append(
            f"{bill.payment_count} payment record{'' if bill.payment_count == 1 else 's'} "
            f"removed, with any cheque or transfer on them"
        )

    if bill.drawer_count:
        lines.append(
            f"{bill.drawer_count} cash drawer "
            f"entr{'y' if bill.drawer_count == 1 else 'ies'} removed"
        )

    return lines or ["Nothing — this bill moved no stock or money."]


def _bill_initial(bill):
    """The bill as the create page's own payload shape, for rehydrating it."""
    return {
        "customer_id": bill.customer_id,
        "bill_date": bill.bill_date.isoformat(),
        "payment_date": timezone.localdate(bill.payments.order_by("paid_at", "pk").first().paid_at).isoformat() if bill.payments.exists() else timezone.localdate().isoformat(),
        "is_walk_in": bill.is_walk_in,
        "walk_in_name": bill.walk_in_name,
        "delivery_charge": f"{bill.delivery_charge:.2f}",
        "discount_amount": f"{bill.discount_amount:.2f}",
        "discount_percent": f"{bill.discount_percent:.2f}",
        # Reopen the bill in the mode it was saved in: a percentage bill shows
        # the % field with its rate, a flat one shows the money field.
        "discount_type": "percent" if bill.discount_percent > 0 else "amount",
        "discount_reason": bill.discount_reason,
        "lines": [
            {
                "product_id": item.product_id,
                "qty": f"{item.qty:.3f}".rstrip("0").rstrip("."),
                "unit_price": f"{item.unit_price:.2f}",
            }
            for item in bill.items.all()
        ],
        "payment": _payment_initial(bill),
    }


def _payment_initial(bill):
    """Unpick the payment rows back into the form's fields.

    Cheques are returned as an array — a bill can carry any number, and the
    page rebuilds one cheque row per entry. The legacy transfer amount is
    folded into the cash row's account so a re-edit of a Mixed bill from the
    old shape still hydrates sensibly.
    """
    payment = {"type": bill.payment_type, "cheques": []}

    for row in bill.payments.prefetch_related("cheques"):
        if row.method == Payment.Method.CASH:
            payment["cash"] = f"{row.amount:.2f}"
            payment["account"] = row.account
        elif row.method == Payment.Method.TRANSFER:
            # Legacy MIXED: the old shape had a separate transfer leg. Treat
            # its account as the cash account so the new Mixed panel finds
            # somewhere to put the destination.
            payment["cash"] = f"{row.amount:.2f}"
            payment["account"] = row.account
        elif row.method == Payment.Method.CHEQUE:
            cheque = row.cheques.first()
            if cheque:
                payment["cheques"].append(
                    {
                        "cheque_no": cheque.cheque_no,
                        "bank_name": cheque.bank_name,
                        "branch": cheque.branch,
                        "acc_no": cheque.acc_no,
                        "amount": f"{cheque.amount:.2f}",
                        "received_date": cheque.received_date.isoformat(),
                        "maturity_date": cheque.maturity_date.isoformat(),
                    }
                )
    return payment


def _edit_gate_key(pk):
    return f"bill_edit_gate:{pk}"


def _read_edit_gate(request, pk):
    """The date and reason this edit was gated on, or None if it wasn't.

    Kept in the session rather than posted with the bill: a hidden field is
    editable by whoever is on the page, and the whole point of the gate is that
    the reason recorded is the one that was confirmed. Keyed by bill, so two
    tabs editing two bills don't wear each other's reason.
    """
    gate = request.session.get(_edit_gate_key(pk))
    if not isinstance(gate, dict):
        return None

    edit_date = _parse_date(gate.get("edit_date"))
    reason = str(gate.get("reason") or "").strip()[:500]
    if edit_date is None:
        # The date is the only required half now — the reason is optional. A
        # gate with no date is old or hand-made and gets sent back through the
        # form rather than saved.
        return None
    return {"edit_date": edit_date, "reason": reason}


@login_required
def bill_edit(request, pk):
    bill = get_object_or_404(Bill.objects.select_related("customer"), pk=pk)
    gate = _read_edit_gate(request, pk)

    # Step 1. The reason gate stands in front of the form: it is a normal HTML
    # POST, where the save below is the form's JSON one, which is what tells
    # the two apart on the one URL.
    if request.method == "POST" and request.content_type != "application/json":
        form = BillEditReasonForm(request.POST)
        if form.is_valid():
            request.session[_edit_gate_key(pk)] = {
                "edit_date": form.cleaned_data["edit_date"].isoformat(),
                "reason": form.cleaned_data["reason"],
            }
            return redirect("core:bill_edit", pk=pk)
        return render(
            request, "core/bill_edit_reason.html", {"bill": bill, "form": form}
        )

    if request.method == "POST":
        # Step 2. The save. The gate is enforced here and not only on the way
        # in: the page posts JSON to this URL, so a save that skipped the gate
        # would otherwise be a bill edited for no recorded reason.
        if gate is None:
            return JsonResponse(
                {
                    "success": False,
                    "error": "This edit needs a date. Reload the page and confirm it.",
                },
                status=400,
            )

        try:
            payload = json.loads(request.body or b"{}")
        except json.JSONDecodeError:
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)

        try:
            bill = _update_bill(
                bill,
                request.user,
                payload,
                gate["edit_date"],
                gate["reason"],
            )
        except BillError as exc:
            # _update_bill is atomic, so the reversal it started is undone too.
            # The gate stays put: the biller is being sent back to the same
            # form to fix the figure, not to re-justify the same edit.
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        # Spent. The next edit of this bill is a new one and asks again.
        request.session.pop(_edit_gate_key(pk), None)

        messages.success(request, f"Bill #{bill.bill_number or bill.pk} was updated.")
        return JsonResponse(
            {
                "success": True,
                "bill_id": bill.pk,
                "redirect": reverse("core:bill_detail", args=[bill.pk]),
            }
        )

    if gate is None or "change" in request.GET:
        # Nothing confirmed yet, or the biller asked to revisit what they said.
        return render(
            request,
            "core/bill_edit_reason.html",
            {
                "bill": bill,
                "form": BillEditReasonForm(
                    initial={
                        "edit_date": (
                            gate["edit_date"] if gate else timezone.localdate()
                        ),
                        "reason": gate["reason"] if gate else "",
                    }
                ),
            },
        )

    # The page prices this bill as though it had never been saved, so the
    # customer it belongs to is offered the balance it would have without it.
    # Every other customer's balance is already free of this bill.
    customers = _billable_customers()
    # A walk-in bill has no customer at all — nothing to insert or price, the
    # walk-in toggle and name are hydrated straight from the bill instead.
    if not bill.is_walk_in and bill.customer not in customers:
        # Retired or turned supplier: whichever this bill was made out to, it
        # still has to be editable.
        customers.insert(0, bill.customer)
    for customer in customers:
        customer.balance_for_bill = (
            customer.balance - bill.balance_change
            if customer.pk == bill.customer_id
            else customer.balance
        )

    context = _bill_form_context(request, customers)
    context.update(
        {
            "bill": bill,
            "save_url": reverse("core:bill_edit", args=[bill.pk]),
            "initial": _bill_initial(bill),
            "is_edit": True,
            "edit_date": gate["edit_date"],
            "edit_reason": gate["reason"],
        }
    )
    return render(request, "core/bill_edit.html", context)


@require_POST
@task_permission_required
def bill_delete(request, pk):
    bill = get_object_or_404(Bill.objects.select_related("customer"), pk=pk)
    label = f"Bill #{bill.bill_number or bill.pk}"
    customer = bill.walk_in_name if bill.is_walk_in else bill.customer.name

    with transaction.atomic():
        _reverse_bill(bill)
        bill.delete()

    messages.success(request, f"{label} for {customer} was deleted and reversed.")
    return redirect("core:bill_list")


# ---------------------------------------------------------------- held bills
# A held bill is dormant: nothing is written to Bill, no stock moves, no
# balance changes. It stores the raw form payload verbatim, so recalling it is
# the same as opening the create page pre-filled with everything the biller
# already typed. Saving from the recall page goes through the normal
# bill_save path and drops the held record.


def _held_bill_label(payload, customer):
    """A short who-and-what for the held bills list."""
    if bool(payload.get("is_walk_in")):
        name = str(payload.get("walk_in_name") or "").strip()
        return (name or "Walk-in") + " (walk-in)"
    if customer is not None:
        return customer.name
    return "Unknown customer"


def _held_bill_snapshot(payload):
    """Item count and subtotal, cached for the list without a JSON parse each
    time. Ignores anything malformed rather than refusing to hold the draft —
    a held bill is a scratchpad, not a submitted one.
    """
    lines = payload.get("lines") if isinstance(payload, dict) else None
    if not isinstance(lines, list):
        return 0, ZERO

    count = 0
    subtotal = ZERO
    for raw in lines:
        if not isinstance(raw, dict):
            continue
        try:
            qty = Decimal(str(raw.get("qty") or "0"))
            price = Decimal(str(raw.get("unit_price") or "0"))
        except InvalidOperation:
            continue
        if qty <= ZERO or price < ZERO:
            continue
        count += 1
        subtotal += (qty * price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return count, subtotal


@require_POST
@login_required
def held_bill_save(request):
    """Park the current form to be recalled and finished later.

    Deliberately forgiving: a held bill is a scratchpad, so anything short of
    unreadable JSON is stored as-is. Full validation waits for the real save
    step, when the biller has actually decided this is the bill they want.
    """
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"success": False, "error": MALFORMED}, status=400)

    lines = payload.get("lines")
    if not isinstance(lines, list) or not lines:
        return JsonResponse(
            {"success": False, "error": "Add at least one product before holding the bill."},
            status=400,
        )

    customer = None
    raw_id = payload.get("customer_id")
    if raw_id not in (None, "", 0, "0"):
        try:
            customer = Customer.objects.filter(pk=int(raw_id)).first()
        except (TypeError, ValueError):
            customer = None

    walk_in_name = str(payload.get("walk_in_name") or "").strip()[:255]
    label = _held_bill_label(payload, customer)
    item_count, subtotal = _held_bill_snapshot(payload)

    held = HeldBill.objects.create(
        customer=customer,
        walk_in_name=walk_in_name if bool(payload.get("is_walk_in")) else "",
        payload=payload,
        label=label,
        item_count=item_count,
        subtotal=subtotal,
        created_by=request.user,
    )
    messages.success(request, f"Held bill for {label} saved. Recall it from Held Bills.")
    return JsonResponse(
        {
            "success": True,
            "held_id": held.pk,
            "redirect": reverse("core:held_bill_list"),
        }
    )


@login_required
def held_bill_list(request):
    held = HeldBill.objects.select_related("customer", "created_by")
    return render(request, "core/held_bills.html", {"held_bills": held})


@login_required
def held_bill_recall(request, pk):
    """Open bill_create with a held bill pre-loaded, as if the biller had
    just finished picking their products. The held record stays put until
    the recalled bill is actually saved, so a mis-click on the recall link
    doesn't lose the draft.
    """
    held = get_object_or_404(HeldBill.objects.select_related("customer"), pk=pk)

    customers = _billable_customers()
    if held.customer is not None and held.customer not in customers:
        # Retired, turned supplier, or the walk-in holding account — the draft
        # still has to be recallable to whichever account it was made against.
        customers.insert(0, held.customer)
    for customer in customers:
        customer.balance_for_bill = customer.balance

    context = _bill_form_context(request, customers)
    # bill_save deletes this held record on success — see bill_save below.
    context.update(
        {
            "save_url": reverse("core:bill_save") + f"?held={held.pk}",
            "initial": held.payload,
            "is_edit": False,
            "held_bill": held,
        }
    )
    return render(request, "core/bill_create.html", context)


@require_POST
@login_required
def held_bill_delete(request, pk):
    held = get_object_or_404(HeldBill, pk=pk)
    label = held.label or f"#{held.pk}"
    held.delete()
    messages.success(request, f"Held bill for {label} was dropped.")
    return redirect("core:held_bill_list")


def _filtered_bills(request):
    month_filter = get_month_filter(request)
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    customer_id = request.GET.get("customer", "").strip()
    selected_customer = int(customer_id) if customer_id.isdigit() else None

    payment_type = request.GET.get("payment_type", "").strip()
    if payment_type not in {value for value, _ in Bill.PaymentType.choices}:
        payment_type = ""
    status = request.GET.get("status", "").strip()
    if status not in {value for value, _ in Bill.Status.choices}:
        status = ""

    query = request.GET.get("q", "").strip()

    bills = _bills_with_counts().annotate(
        # paid_amount can run past total_amount when a payment also clears old
        # debt, and a bill can't owe less than nothing.
        outstanding=Greatest(
            F("total_amount") - F("paid_amount"), Value(ZERO), output_field=MONEY
        )
    )
    bills = month_filter.apply(bills, field="bill_date").order_by(
        "-bill_date", "-bill_number", "-pk"
    )

    if from_date:
        bills = bills.filter(bill_date__gte=from_date)
    if to_date:
        bills = bills.filter(bill_date__lte=to_date)
    if selected_customer:
        bills = bills.filter(customer_id=selected_customer)
    if payment_type:
        bills = bills.filter(payment_type=payment_type)
    if status:
        bills = bills.filter(status=status)

    if query:
        # Free-text search across every page, not just the loaded one: find a
        # bill by its number ("123" or "#123"), the account customer's name, or
        # the walk-in name written on the till. A bare number matches the bill
        # id exactly so "123" doesn't also drag in every bill totalling 1,230.
        q_filter = (
            Q(customer__name__icontains=query)
            | Q(walk_in_name__icontains=query)
        )
        digits = query.lstrip("#").strip()
        if digits.isdigit():
            q_filter |= Q(bill_number=int(digits))
        bills = bills.filter(q_filter)

    return (
        bills,
        from_date,
        to_date,
        selected_customer,
        payment_type,
        status,
        query,
        month_filter,
    )


@login_required
def bill_list(request):
    (
        bills,
        from_date,
        to_date,
        selected_customer,
        payment_type,
        status,
        query,
        month_filter,
    ) = _filtered_bills(request)

    # Paginate before the per-row work below: _reversal_summary queries per
    # bill, so priced over the whole filtered set it would cost a page's worth
    # of queries for every bill the operator cannot see.
    page_obj = _paginate(request, bills)
    for bill in page_obj:
        bill.reverses = json.dumps(_reversal_summary(bill))

    return render(
        request,
        "core/bill_list.html",
        {
            "page_obj": page_obj,
            # The page's rows. The template iterates this, so it never has to
            # know whether it was handed a page or a plain list.
            "bills": page_obj.object_list,
            "customers": Customer.objects.filter(is_walk_in_account=False),
            "from_date": from_date,
            "to_date": to_date,
            "selected_customer": selected_customer,
            "payment_type": payment_type,
            "status": status,
            "query": query,
            "month_filter": month_filter,
            "payment_types": Bill.PaymentType.choices,
            "statuses": Bill.Status.choices,
            "is_filtered": bool(
                from_date
                or to_date
                or selected_customer
                or payment_type
                or status
                or query
                or not month_filter.is_all_time
            ),
        },
    )


@login_required
def bill_list_excel(request):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    bills, _, _, _, _, _, _, _ = _filtered_bills(request)

    wb = Workbook()
    ws = wb.active
    ws.title = "Bills"

    headers = [
        "Bill No",
        "Date",
        "Customer Name",
        "Status",
        "Payment Type",
        "Total Amount",
        "Paid Amount",
        "Outstanding",
    ]
    
    header_font = Font(bold=True)
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num, value=header)
        cell.font = header_font

    total_amount_sum = Decimal("0.00")
    paid_amount_sum = Decimal("0.00")
    outstanding_sum = Decimal("0.00")

    row = 2
    for bill in bills:
        customer_name = (
            bill.customer.name if bill.customer
            else (bill.walk_in_name or "Walk-in Customer")
        )
        total_amount = bill.total_amount
        paid_amount = bill.paid_amount
        outstanding = bill.outstanding

        total_amount_sum += total_amount
        paid_amount_sum += paid_amount
        outstanding_sum += outstanding

        ws.cell(row=row, column=1, value=f"#{bill.bill_number:04d}" if bill.bill_number else f"#{bill.pk:04d}")
        ws.cell(row=row, column=2, value=bill.bill_date.strftime("%Y-%m-%d") if bill.bill_date else "")
        ws.cell(row=row, column=3, value=customer_name)
        ws.cell(row=row, column=4, value=bill.get_status_display())
        ws.cell(row=row, column=5, value=bill.get_payment_type_display())
        ws.cell(row=row, column=6, value=float(total_amount))
        ws.cell(row=row, column=7, value=float(paid_amount))
        ws.cell(row=row, column=8, value=float(outstanding))
        row += 1

    # Add totals row
    ws.cell(row=row, column=5, value="Totals:")
    ws.cell(row=row, column=5).font = header_font
    
    total_cell = ws.cell(row=row, column=6, value=float(total_amount_sum))
    total_cell.font = header_font
    
    paid_cell = ws.cell(row=row, column=7, value=float(paid_amount_sum))
    paid_cell.font = header_font
    
    out_cell = ws.cell(row=row, column=8, value=float(outstanding_sum))
    out_cell.font = header_font

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = 'attachment; filename="bills.xlsx"'
    wb.save(response)
    return response


# ------------------------------------------------------------------ cheques
# A cheque is money we are counting on but do not have. Pending and deposited
# all three mean the customer remains credited; held is a postponed cheque,
# while bounced means the credit is subsequently reversed.
#
# The very same statuses drive an issued cheque (one we wrote to pay a
# supplier) too, just in the opposite direction on the balance: pending and
# deposited both mean the supplier still has our cheque and can expect the
# money, so it counts as paid; held and bounced mean it doesn't, so the debt
# to them comes back.

#: Statuses where the cheque's amount is still credited to the customer.
CREDITED_CHEQUE_STATUSES = {
    Cheque.Status.PENDING,
    Cheque.Status.DEPOSITED,
    Cheque.Status.HELD,
}


def _cheque_credit(status, amount):
    """What a cheque in this state contributes to its customer's balance."""
    return amount if status in CREDITED_CHEQUE_STATUSES else ZERO


def _cheque_balance_effect(cheque, status, amount):
    """Signed contribution one cheque state makes to Customer.balance.

    A received cheque raises the balance while it's good (the customer owes
    less). An issued cheque is the mirror image: while it's good it counts
    as money already paid out, which *lowers* the supplier's balance (what
    we owe them), so the same credited states contribute the negative of
    the amount instead.
    """
    magnitude = _cheque_credit(status, amount)
    return -magnitude if cheque.is_issued else magnitude


def _sync_supplier_bill_for_cheque(cheque, delta):
    """Keep a supplier bill's paid_amount and status in step with one of its
    issued cheques changing status.

    `delta` is the balance move `_move_balance_for_cheque` / `cheque_delete`
    just applied to Customer.balance. paid_amount moves the opposite way:
    the balance rising (we owe them again) means less has actually been
    paid, and the balance falling (freshly counted as paid) means more has.
    A detached issued cheque (no supplier_bill — the overpayment spillover)
    has no bill to keep in step, so this is a no-op for those.
    """
    if not (cheque.is_issued and cheque.supplier_bill_id):
        return
    SupplierBill.objects.filter(pk=cheque.supplier_bill_id).update(
        paid_amount=F("paid_amount") - delta
    )
    bill = SupplierBill.objects.get(pk=cheque.supplier_bill_id)
    _refresh_supplier_bill_status(bill)


def _move_balance_for_cheque(cheque, was_status, was_amount):
    """Move the customer's balance by the difference the change makes.

    One rule covers every transition, including an amount correction:

        pending  -> deposited   nothing moves, we still expect the money
        pending  -> held        no balance move; the cheque is postponed
        deposited-> bounced     same, even though it had cleared
        bounced  -> pending     re-presented, credit goes back on
        amount 100 -> 150       while credited, 50 more is owed to us

    Runs the same on an issued cheque (one that pays a supplier bill), just
    signed the other way by _cheque_balance_effect — and there it also keeps
    the bill's paid_amount and status in step, since that side counts a
    cheque as paid the moment it's issued rather than waiting for it to clear.

    Returns the signed move, for the message.

    Also keeps `bounced_at` in step with the status: stamped with today the
    moment a cheque lands on Bounced, cleared the moment it moves off again.
    That date is what the ledger's "Returned Cheque" line is dated on — see
    _ledger_rows — so a cheque that bounces more than once (re-presented,
    bounces again) always carries the date of its *current* bounce.
    """
    delta = _cheque_balance_effect(cheque, cheque.status, cheque.amount) - _cheque_balance_effect(
        cheque, was_status, was_amount
    )
    if delta:
        # F() so a balance moved elsewhere in the meantime is adjusted rather
        # than overwritten.
        Customer.objects.filter(pk=cheque.customer_id).update(
            balance=F("balance") + delta
        )
        if cheque.bill_id:
            Bill.objects.filter(pk=cheque.bill_id).update(
                balance_change=F("balance_change") + delta
            )
        _sync_supplier_bill_for_cheque(cheque, delta)

    if cheque.status == Cheque.Status.BOUNCED and was_status != Cheque.Status.BOUNCED:
        cheque.bounced_at = timezone.localdate()
        cheque.save(update_fields=["bounced_at"])
    elif cheque.status != Cheque.Status.BOUNCED and was_status == Cheque.Status.BOUNCED:
        cheque.bounced_at = None
        cheque.save(update_fields=["bounced_at"])

    return delta


def _cheque_balance_note(cheque, delta):
    """Say what the balance did, since the operator can't see it happen."""
    if not delta:
        return ""
    cheque.customer.refresh_from_db()
    if cheque.is_issued:
        if delta > 0:
            return (
                f" We owe {cheque.customer.name} {delta:.2f} again — "
                f"balance is now {cheque.customer.balance:.2f}."
            )
        return (
            f" {abs(delta):.2f} now counted as paid to {cheque.customer.name} — "
            f"balance is now {cheque.customer.balance:.2f}."
        )
    if delta < 0:
        return (
            f" {cheque.customer.name} owes {abs(delta):.2f} again — "
            f"balance is now {cheque.customer.balance:.2f}."
        )
    return (
        f" {cheque.customer.name} is credited {delta:.2f} — "
        f"balance is now {cheque.customer.balance:.2f}."
    )


def _safe_next_url(request, fallback_url):
    """`next` from the form or query string, if it is a same-site path.

    List pages' action forms carry `next` — the exact page, filters and sort
    they were on — so finishing an action lands back there instead of on page 1
    of the default view. Only same-site paths are honoured: `next` arrives from
    a form field that anyone can edit, and an open redirect is not worth it.
    """
    target = request.POST.get("next") or request.GET.get("next") or ""
    if target and url_has_allowed_host_and_scheme(
        target,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return target
    return fallback_url


def _cheque_return_url(request, fallback="core:cheque_list"):
    """Where to send the operator after a cheque action."""
    return _safe_next_url(request, reverse(fallback))


def _redirect_back_to_cheques(request):
    return redirect(_cheque_return_url(request))


def _change_cheque_status(pk, status, bounce_new_date=None, maturity_date=None, actor=None):
    """Move one cheque to `status`, shifting the balance if that status needs it.

    Returns (cheque, delta). `delta` is None when the cheque was already in
    that status and nothing was touched.
    """
    cheque = get_object_or_404(Cheque.objects.select_related("customer"), pk=pk)
    if cheque.payment.settlement_id:
        from .settlements import change_settlement_cheque_status
        return change_settlement_cheque_status(pk, status, actor=actor,
            bounce_new_date=bounce_new_date, maturity_date=maturity_date)
    was_status, was_amount = cheque.status, cheque.amount

    if cheque.status == status:
        return cheque, None

    fields = ["status"]
    with transaction.atomic():
        cheque.status = status
        if bounce_new_date is not None:
            cheque.bounce_new_date = bounce_new_date
            fields.append("bounce_new_date")
        if maturity_date is not None and cheque.maturity_date != maturity_date:
            cheque.maturity_date = maturity_date
            fields.append("maturity_date")
        cheque.save(update_fields=fields)
        delta = _move_balance_for_cheque(cheque, was_status, was_amount)
    return cheque, delta


def _set_cheque_status(request, pk, status, bounce_new_date=None, maturity_date=None):
    cheque, delta = _change_cheque_status(
        pk, status, bounce_new_date, maturity_date, actor=request.user
    )

    if delta is None:
        messages.info(
            request,
            f"Cheque {cheque.cheque_no} is already {cheque.get_status_display().lower()}.",
        )
        return _redirect_back_to_cheques(request)

    messages.success(
        request,
        f"Cheque {cheque.cheque_no} marked {cheque.get_status_display().lower()}."
        + _cheque_balance_note(cheque, delta),
    )
    return _redirect_back_to_cheques(request)


@require_POST
@login_required
def cheque_deposit(request, pk):
    # Deliberately no balance change: the credit went on when the cheque was
    # taken, and clearing the bank only confirms it.
    return _set_cheque_status(request, pk, Cheque.Status.DEPOSITED)


@require_POST
@login_required
def cheque_hold(request, pk):
    cheque = get_object_or_404(Cheque, pk=pk)
    new_date = _parse_date(request.POST.get("maturity_date")) or cheque.maturity_date
    if new_date < cheque.received_date:
        messages.error(request, "Maturity date cannot be before the received date.")
        return _redirect_back_to_cheques(request)
    return _set_cheque_status(
        request,
        pk,
        Cheque.Status.HELD,
        maturity_date=new_date,
    )


@require_POST
@login_required
def cheque_bounce(request, pk):
    new_date = _parse_date(request.POST.get("bounce_new_date"))
    if new_date is None:
        messages.error(
            request, "Enter the date the cheque is expected to be re-presented."
        )
        return _redirect_back_to_cheques(request)
    return _set_cheque_status(request, pk, Cheque.Status.BOUNCED, new_date)


@require_POST
@super_admin_required
def cheque_delete(request, pk):
    """Remove a cheque that should never have been recorded.

    Not a bounce — that is a real event with its own status. This is for a
    cheque entered in error, so it takes the payment with it.
    """
    cheque = get_object_or_404(Cheque.objects.select_related("customer"), pk=pk)
    if cheque.payment.settlement_id:
        messages.info(request, "Correct or cancel the complete settlement to keep all payment methods synchronized.")
        return redirect("core:customer_settlement_detail", pk=cheque.payment.settlement_id)

    if cheque.status == Cheque.Status.DEPOSITED:
        messages.error(
            request,
            f"Cheque {cheque.cheque_no} has been deposited, so it can't be deleted. "
            f"The money is in the bank — mark it returned if it came back.",
        )
        return _redirect_back_to_cheques(request)

    owner_id = _payment_customer_id(cheque.payment)
    request.POST = request.POST.copy()
    request.POST["reason"] = request.POST.get("reason", "").strip() or (
        f"Cheque {cheque.cheque_no} deleted in error"
    )
    return customer_payment_delete(request, owner_id, cheque.payment_id)


@super_admin_required
def cheque_edit(request, pk):
    cheque = get_object_or_404(Cheque.objects.select_related("customer"), pk=pk)
    if cheque.payment.settlement_id:
        messages.info(request, "Correct or cancel the complete settlement to keep all payment methods synchronized.")
        return redirect("core:customer_settlement_detail", pk=cheque.payment.settlement_id)
    was_status, was_amount, was_received_date = cheque.status, cheque.amount, cheque.received_date

    form = ChequeForm(request.POST or None, instance=cheque)
    if request.method == "POST" and form.is_valid():
        with transaction.atomic():
            cheque = form.save()
            payment = Payment.objects.select_for_update().get(
                pk=cheque.payment_id, is_voided=False
            )
            amount_delta = cheque.amount - was_amount
            if amount_delta:
                payment.amount = cheque.amount
                payment.save(update_fields=["amount"])
                if cheque.bill_id:
                    Bill.objects.filter(pk=cheque.bill_id).update(
                        paid_amount=F("paid_amount") + amount_delta
                    )
                    bill = Bill.objects.get(pk=cheque.bill_id)
                    _refresh_bill_status(bill)
                PaymentEditAudit.objects.create(
                    payment=payment,
                    original_date=timezone.localtime(payment.paid_at).date(),
                    original_amount=payment.amount - amount_delta,
                    new_date=cheque.received_date,
                    new_amount=payment.amount,
                    reason=form.cleaned_data["amount_change_reason"].strip(),
                    edited_by=request.user,
                )
            if cheque.received_date != was_received_date:
                payment.paid_at = timezone.localtime(payment.paid_at).replace(
                    year=cheque.received_date.year,
                    month=cheque.received_date.month,
                    day=cheque.received_date.day,
                )
                payment.save(update_fields=["paid_at"])
                ChequeReceivedDateEditAudit.objects.create(
                    cheque=cheque,
                    original_date=was_received_date,
                    new_date=cheque.received_date,
                    reason=form.cleaned_data["received_date_change_reason"].strip(),
                    edited_by=request.user,
                )
            delta = _move_balance_for_cheque(cheque, was_status, was_amount)

        messages.success(
            request,
            f"Cheque {cheque.cheque_no} was updated." + _cheque_balance_note(cheque, delta),
        )
        return _redirect_back_to_cheques(request)

    return render(
        request,
        "core/cheque_edit.html",
        {
            "form": form,
            "cheque": cheque,
            "credited": was_status in CREDITED_CHEQUE_STATUSES,
            # Carried through the GET and the POST so Save and Cancel both
            # return to the list page the operator came from.
            "next_url": _cheque_return_url(request),
        },
    )


@login_required
def cheque_list_excel(request):
    """Download the cheque list as an .xlsx, honouring the same status /
    customer / maturity-range filters as the page."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    status = request.GET.get("status", "").strip()
    if status not in {value for value, _ in Cheque.Status.choices}:
        status = ""
    customer_id = request.GET.get("customer", "").strip()
    selected_customer = int(customer_id) if customer_id.isdigit() else None
    sort = request.GET.get("sort", "").strip()
    if sort not in CHEQUE_SORTS:
        sort = CHEQUE_SORT_DEFAULT
    month_filter = get_month_filter(request)
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    cheques = Cheque.objects.select_related("customer", "bill", "supplier_bill", "payment")
    cheques = month_filter.apply(cheques, field="received_date")
    if status:
        cheques = cheques.filter(status=status)
    if selected_customer:
        cheques = cheques.filter(customer_id=selected_customer)
    if from_date:
        cheques = cheques.filter(maturity_date__gte=from_date)
    if to_date:
        cheques = cheques.filter(maturity_date__lte=to_date)
    cheques = cheques.order_by(*CHEQUE_SORTS[sort])

    wb = Workbook()
    ws = wb.active
    ws.title = "Cheques"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    right = Alignment(horizontal="right")
    center = Alignment(horizontal="center")

    ws["A1"] = "Senovka Plastics — Cheques"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:J1")

    # Filter summary
    filter_bits = [f"Received: {month_filter.label}"]
    if status:
        label = dict(Cheque.Status.choices).get(status, status.title())
        filter_bits.append(f"Status: {label}")
    if selected_customer:
        cust = Customer.objects.filter(pk=selected_customer).first()
        if cust:
            filter_bits.append(f"Customer: {cust.name}")
    if from_date:
        filter_bits.append(f"Maturity from {from_date.strftime('%d %b %Y')}")
    if to_date:
        filter_bits.append(f"Maturity to {to_date.strftime('%d %b %Y')}")

    ws["A2"] = "Filters"
    ws["A2"].font = Font(bold=True)
    ws["B2"] = " · ".join(filter_bits) if filter_bits else "None"
    ws.merge_cells("B2:F2")
    ws["G2"] = "Generated"
    ws["G2"].font = Font(bold=True)
    ws["H2"] = timezone.localtime().strftime("%d %b %Y %H:%M")
    ws.merge_cells("H2:J2")

    HEADERS = [
        "No", "Cheque No", "Bill No", "Customer", "Bank", "Branch",
        "Amount", "Received", "Maturity", "Status",
    ]
    header_row = 4
    for idx, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center

    row = header_row + 1
    total = Decimal("0.00")
    for i, cheque in enumerate(cheques, start=1):
        bill_ref = _cheque_bill_ref(cheque) or _cheque_supplier_bill_ref(cheque)
        ws.cell(row=row, column=1, value=i).alignment = center
        ws.cell(row=row, column=2, value=cheque.cheque_no)
        ws.cell(row=row, column=3,
                value=f"#{bill_ref}" if bill_ref else "—").alignment = center
        ws.cell(row=row, column=4, value=cheque.customer.name)
        ws.cell(row=row, column=5, value=cheque.bank_name)
        ws.cell(row=row, column=6, value=cheque.branch or "")
        c = ws.cell(row=row, column=7, value=float(cheque.amount))
        c.number_format = "#,##0.00"; c.alignment = right
        ws.cell(row=row, column=8, value=cheque.received_date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=9, value=cheque.maturity_date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=10, value=cheque.get_status_display()).alignment = center
        total += cheque.amount
        row += 1

    # Total
    ws.cell(row=row, column=6, value="Total").font = Font(bold=True)
    ws.cell(row=row, column=6).alignment = right
    c = ws.cell(row=row, column=7, value=float(total))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)

    ws.freeze_panes = f"A{header_row + 1}"

    widths = {"A": 5, "B": 14, "C": 10, "D": 26, "E": 20, "F": 16,
              "G": 14, "H": 12, "I": 12, "J": 12}
    for letter, width in widths.items():
        ws.column_dimensions[letter].width = width

    today = timezone.localdate()
    stamp = today.strftime("%Y-%m-%d")

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="cheques_{stamp}.xlsx"'
    )
    return response


# How the cheque list may be ordered. Grouping is always by (received date,
# customer); the sort only decides which order those groups come out in. Each
# tuple is the ORM ordering that keeps same-(received_date, customer) rows
# adjacent so a single linear pass can group them.
CHEQUE_SORTS = {
    "received_desc": ["-received_date", "customer__name", "maturity_date", "id"],
    "received_asc": ["received_date", "customer__name", "maturity_date", "id"],
    "customer": ["customer__name", "-received_date", "maturity_date", "id"],
}
CHEQUE_SORT_DEFAULT = "received_desc"


def _cheque_bill_ref(cheque):
    """The sales bill this cheque paid, however it got attached.

    A cheque taken at bill-save time carries ``bill`` directly; one that
    arrived later at settlement may only reach the bill through its payment.
    Prefer the direct link, fall back to the payment's, and return ``None``
    when the cheque isn't tied to a bill at all (a detached top-up)."""
    if cheque.bill_id:
        return cheque.bill_id
    payment = cheque.payment
    return payment.bill_id if payment and payment.bill_id else None


def _cheque_supplier_bill_ref(cheque):
    """The supplier bill this issued cheque paid, mirroring _cheque_bill_ref.

    Same two ways in: written straight onto the cheque when it was raised
    against a specific bill, or (for a spillover cheque with no bill of its
    own) not at all — same ``None`` result a detached top-up on the sales
    side gets."""
    if cheque.supplier_bill_id:
        return cheque.supplier_bill_id
    payment = cheque.payment
    return payment.supplier_bill_id if payment and payment.supplier_bill_id else None


@login_required
def cheque_list(request):
    today = timezone.localdate()
    horizon = today + timedelta(days=CHEQUE_WARNING_DAYS)

    status = request.GET.get("status", "").strip()
    if status not in {value for value, _ in Cheque.Status.choices}:
        status = ""

    customer_id = request.GET.get("customer", "").strip()
    selected_customer = int(customer_id) if customer_id.isdigit() else None

    sort = request.GET.get("sort", "").strip()
    if sort not in CHEQUE_SORTS:
        sort = CHEQUE_SORT_DEFAULT

    # Scope defaults to the current month's *received* cheques. The month is
    # matched on received_date (not maturity), which is what the grouping is
    # keyed on too. `?month=all` opens it up to every month.
    month_filter = get_month_filter(request)

    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    cheques = Cheque.objects.select_related("customer", "bill", "supplier_bill", "payment")

    # Viewing the current month: also pull in cheques received in EARLIER
    # months that are still pending and due (or overdue). A cheque taken in
    # September that matures in October is October's job to deposit, but a
    # list scoped purely to the received month would hide it exactly when it
    # needs chasing. Other months stay a plain received-month view.
    carries_earlier = (
        not month_filter.is_all_time and month_filter.start <= today <= month_filter.end
    )
    if carries_earlier:
        cheques = cheques.filter(
            Q(received_date__gte=month_filter.start, received_date__lte=month_filter.end)
            | Q(
                status=Cheque.Status.PENDING,
                received_date__lt=month_filter.start,
                maturity_date__lte=horizon,
            )
        )
    else:
        cheques = month_filter.apply(cheques, field="received_date")
    if status:
        cheques = cheques.filter(status=status)
    if selected_customer:
        cheques = cheques.filter(customer_id=selected_customer)
    if from_date:
        cheques = cheques.filter(maturity_date__gte=from_date)
    if to_date:
        cheques = cheques.filter(maturity_date__lte=to_date)

    cheques = cheques.order_by(*CHEQUE_SORTS[sort])

    # Counted off the filtered set rather than the page: this banner warns the
    # operator what is waiting on them across the whole filter, and a count
    # that only saw page 1 would quietly under-report it.
    due_count = cheques.filter(
        status=Cheque.Status.PENDING, maturity_date__lte=horizon
    ).count()

    # Group by (received date, customer). The queryset ordering above keeps
    # every such run contiguous, so one linear pass builds the groups. A group
    # holds cheques with differing maturity dates side by side — each keeps its
    # own — which is exactly the point: one customer's same-day drop-off reads
    # as a single batch.
    groups = []
    current = None
    for cheque in cheques:
        _annotate_cheque(cheque, today, CHEQUE_WARNING_DAYS)
        cheque.is_earlier_month = (
            carries_earlier and cheque.received_date < month_filter.start
        )

        key = (cheque.received_date, cheque.customer_id)
        if current is None or current["key"] != key:
            current = {
                "key": key,
                "received_date": cheque.received_date,
                "customer": cheque.customer,
                "cheques": [],
                "total": Decimal("0.00"),
                "due_count": 0,
            }
            groups.append(current)
        current["cheques"].append(cheque)
        current["total"] += cheque.amount
        if cheque.is_due_soon:
            current["due_count"] += 1

    # Paginate whole groups, never a half-group split across a page boundary.
    page_obj = _paginate(request, groups)

    return render(
        request,
        "core/cheque_list.html",
        {
            "page_obj": page_obj,
            "groups": page_obj.object_list,
            "customers": Customer.objects.filter(cheques__isnull=False).distinct(),
            "status": status,
            "selected_customer": selected_customer,
            "sort": sort,
            "month_filter": month_filter,
            "from_date": from_date,
            "to_date": to_date,
            "statuses": Cheque.Status.choices,
            "is_filtered": bool(
                status or selected_customer or from_date or to_date
                or not month_filter.is_all_time or sort != CHEQUE_SORT_DEFAULT
            ),
            "due_count": due_count,
            "warning_days": CHEQUE_WARNING_DAYS,
            "today": today,
            "maturity_summary": _maturity_summary(today, horizon),
            "active_tab": "all",
        },
    )


MATURITY_WINDOWS = (3, 7, 14, 30)
MATURITY_SOON_DEFAULT_DAYS = 7


def _plural_days(n):
    return f"{n} day{'' if n == 1 else 's'}"


def _annotate_cheque(cheque, today, warn_days):
    """Fill in everything a cheque row needs to show its maturity clearly.

    `maturity_state` is only ever set for a pending cheque — a deposited,
    held or returned one has nothing left to chase on its maturity date:
      overdue — the date has passed
      today   — falls due today
      soon    — inside the warning window
      later   — still comfortably ahead
    """
    cheque.bill_ref = _cheque_bill_ref(cheque)
    cheque.supplier_bill_ref = _cheque_supplier_bill_ref(cheque)
    cheque.is_due_soon = (
        cheque.status == Cheque.Status.PENDING
        and cheque.maturity_date <= today + timedelta(days=warn_days)
    )

    days = (cheque.maturity_date - today).days
    cheque.days_to_maturity = days
    cheque.maturity_state = ""
    cheque.maturity_label = ""
    if cheque.status != Cheque.Status.PENDING:
        return
    if days < 0:
        cheque.maturity_state = "overdue"
        cheque.maturity_label = f"Overdue {_plural_days(-days)}"
    elif days == 0:
        cheque.maturity_state = "today"
        cheque.maturity_label = "Due today"
    elif days <= warn_days:
        cheque.maturity_state = "soon"
        cheque.maturity_label = f"Due in {_plural_days(days)}"
    else:
        cheque.maturity_state = "later"
        cheque.maturity_label = f"In {_plural_days(days)}"


def _maturity_summary(today, horizon):
    """Pending cheques due inside the warning window, across every month.

    Deliberately not scoped to the month or filters on screen: the banner is a
    reminder of what is waiting, and a cheque received last month is just as
    waiting as one received today.
    """
    month_start = today.replace(day=1)
    summary = Cheque.objects.filter(
        status=Cheque.Status.PENDING, maturity_date__lte=horizon
    ).aggregate(
        total=Count("pk"),
        overdue=Count("pk", filter=Q(maturity_date__lt=today)),
        due_today=Count("pk", filter=Q(maturity_date=today)),
        earlier=Count("pk", filter=Q(received_date__lt=month_start)),
    )
    summary["soon"] = summary["total"] - summary["overdue"] - summary["due_today"]
    return summary


MATURITY_SCOPES = ("soon", "pending", "all")


@login_required
def cheque_maturity_soon(request):
    """The cheque maturity desk: one list to review and manage every cheque.

    `show` picks how much of it to see:
      soon    — pending cheques overdue or due inside the chosen window (default)
      pending — every pending cheque, however far off its maturity date is
      all     — every cheque in any status, optionally narrowed by `status`

    None of these look at the received month: what matters here is when the
    money is due, not when the cheque arrived. In "Maturity Check" mode
    (?check=1) each row gets a checkbox so a batch can be marked in one go.
    """
    today = timezone.localdate()

    try:
        days = int(request.GET.get("days", ""))
    except ValueError:
        days = MATURITY_SOON_DEFAULT_DAYS
    if days not in MATURITY_WINDOWS:
        days = MATURITY_SOON_DEFAULT_DAYS
    horizon = today + timedelta(days=days)

    show = request.GET.get("show", "").strip()
    if show not in MATURITY_SCOPES:
        show = "soon"

    status = request.GET.get("status", "").strip()
    if status not in {value for value, _ in Cheque.Status.choices}:
        status = ""

    customer_id = request.GET.get("customer", "").strip()
    selected_customer = int(customer_id) if customer_id.isdigit() else None

    base = Cheque.objects.select_related("customer", "bill", "supplier_bill", "payment")
    if selected_customer:
        base = base.filter(customer_id=selected_customer)

    # Tab badges are counted on the customer-filtered set, not the page, so
    # switching tab tells you what is there before you click.
    pending = base.filter(status=Cheque.Status.PENDING)
    scope_counts = {
        "soon": pending.filter(maturity_date__lte=horizon).count(),
        "pending": pending.count(),
        "all": base.count(),
    }

    if show == "soon":
        cheques = pending.filter(maturity_date__lte=horizon).order_by(
            "maturity_date", "customer__name", "id"
        )
    elif show == "pending":
        cheques = pending.order_by("maturity_date", "customer__name", "id")
    else:
        if status:
            base = base.filter(status=status)
        # Newest maturity first: the far past is mostly settled history.
        cheques = base.order_by("-maturity_date", "customer__name", "id")

    rows = list(cheques)
    totals = {"overdue": ZERO, "today": ZERO, "soon": ZERO, "later": ZERO}
    counts = {"overdue": 0, "today": 0, "soon": 0, "later": 0}
    this_month = today.replace(day=1)
    for cheque in rows:
        _annotate_cheque(cheque, today, days)
        cheque.is_earlier_month = cheque.received_date.replace(day=1) < this_month
        if cheque.maturity_state:
            totals[cheque.maturity_state] += cheque.amount
            counts[cheque.maturity_state] += 1

    page_obj = _paginate(request, rows)

    return render(
        request,
        "core/cheque_maturity_soon.html",
        {
            "page_obj": page_obj,
            "cheques": page_obj.object_list,
            "customers": Customer.objects.filter(cheques__isnull=False).distinct(),
            "selected_customer": selected_customer,
            "days": days,
            "windows": MATURITY_WINDOWS,
            "show": show,
            "status": status,
            "statuses": Cheque.Status.choices,
            "scope_counts": scope_counts,
            "today": today,
            "total_count": len(rows),
            "total_amount": sum((c.amount for c in rows), ZERO),
            "counts": counts,
            "totals": totals,
            "check_mode": request.GET.get("check") == "1",
            "maturity_summary": _maturity_summary(
                today, today + timedelta(days=CHEQUE_WARNING_DAYS)
            ),
            "active_tab": "maturity",
        },
    )


@require_POST
@login_required
def cheque_bulk_status(request):
    """Maturity Check: mark several cheques deposited, held or returned at once."""
    actions = {
        "deposit": Cheque.Status.DEPOSITED,
        "hold": Cheque.Status.HELD,
        "bounce": Cheque.Status.BOUNCED,
    }
    action = request.POST.get("action", "")
    ids = [int(v) for v in request.POST.getlist("cheque_ids") if v.isdigit()]

    if not ids:
        messages.error(request, "Tick at least one cheque first.")
        return _redirect_back_to_cheques(request)
    if action not in actions:
        messages.error(request, "Choose what to do with the selected cheques.")
        return _redirect_back_to_cheques(request)

    status = actions[action]
    new_date = None
    if status == Cheque.Status.BOUNCED:
        new_date = _parse_date(request.POST.get("bounce_new_date"))
        if new_date is None:
            messages.error(
                request, "Enter the date the cheques are expected to be re-presented."
            )
            return _redirect_back_to_cheques(request)

    changed = skipped = 0
    with transaction.atomic():
        for pk in Cheque.objects.filter(pk__in=ids).order_by("pk").values_list("pk", flat=True):
            _cheque, delta = _change_cheque_status(pk, status, new_date, actor=request.user)
            if delta is None:
                skipped += 1
            else:
                changed += 1

    label = Cheque.Status(status).label.lower()
    if changed:
        note = (
            ""
            if status == Cheque.Status.DEPOSITED
            else " Customer balances were adjusted where needed."
        )
        text = f"{changed} cheque{'' if changed == 1 else 's'} marked {label}.{note}"
        if skipped:
            text += f" {skipped} already {label}, left as they were."
        messages.success(request, text)
    else:
        messages.info(request, f"Nothing changed — the selected cheques are already {label}.")
    return _redirect_back_to_cheques(request)


# -------------------------------------------------------------- cash drawer
# Money comes in only by saving a bill; this page is where it leaves.


def _account_banked(account, month_filter=None):
    """What bill payments have put into one account, for one month.

    Read off CashTransfer, which is the only place an account is recorded.
    Manual transfers on this page are CashDrawer rows with no account column,
    so they lower the drawer without ever reaching this figure.

    Scoped to `month_filter` when one is given (and not all-time): the two
    account tiles are a *monthly* tally that starts fresh each month, so a new
    month reads zero until transfers land in it — no stored counter to reset,
    the sum simply covers a different window. transferred_at is a datetime, so
    the window is [first of month, first of next month) rather than the
    inclusive DateField bound MonthFilter.apply uses.
    """
    qs = CashTransfer.objects.filter(to_account=account)
    if month_filter is not None and not month_filter.is_all_time:
        # __date compares the local calendar date of the aware datetime against
        # a plain date — no naive-datetime timezone warning, and the inclusive
        # end bound matches how MonthFilter frames a month elsewhere.
        qs = qs.filter(
            transferred_at__date__gte=month_filter.start,
            transferred_at__date__lte=month_filter.end,
        )
    return qs.aggregate(
        total=Coalesce(Sum("amount"), ZERO, output_field=MONEY)
    )["total"]


def _is_manual(entry):
    """Whether this row was typed by hand rather than written by a bill.

    A bill-linked row belongs to that bill's payment: editing or deleting it
    here would put the drawer out of step with the bill it came from, and the
    bill would go on insisting the cash arrived. Those are corrected by editing
    the bill.
    """
    return not (entry.bill_id or entry.supplier_bill_id or entry.payment_id)


def _cash_drawer_balance_as_of(on_date):
    """What the drawer held at the end of `on_date`."""
    return _cash_drawer_balance(CashDrawer.objects.filter(txn_date__lte=on_date))


def _cash_drawer_page(
    request, out_form, edit_form=None, edit_entry=None, in_form=None, adjust_form=None
):
    """Render the drawer log.

    Shared by the list, cash_drawer_edit (which re-renders this whole page
    when a correction fails validation), cash_drawer_insert (same story
    for a failed top-up), and cash_drawer_adjust (same, for a failed
    balance correction) — the running balance, the totals and the filters
    all have to come back with it, and rebuilding them is this function.
    """
    # The edit modal is one form reused by every row, filled in by JS from the
    # row's data attributes. Even with nothing being edited it has to render its
    # widgets, or there would be no fields for that script to fill.
    if edit_form is None:
        edit_form = CashDrawerEditForm()
    if in_form is None:
        in_form = CashDrawerInForm(initial={"txn_date": timezone.localdate()})

    balance = _cash_drawer_balance()

    # Only a super admin can see/submit the adjust modal, so there is nothing
    # to build for anyone else.
    if adjust_form is None and request.user.has_erp_permission("cash_drawer.edit"):
        adjust_form = CashDrawerAdjustForm(
            initial={"adjustment_date": timezone.localdate()},
            balance_as_of=_cash_drawer_balance_as_of,
        )

    # Monthly filter — the same shape used across the rest of the app.
    # Defaults to the current month so a first page load is scoped, with the
    # All time toggle to see everything. From/to still accepted as an
    # optional finer-grain override (used by exports/bookmarks).
    month_filter = get_month_filter(request)
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    entries = CashDrawer.objects.select_related("bill", "bill__customer", "payment", "payment__customer", "payment__settlement", "payment__settlement__customer").prefetch_related("payment__cheques")
    if from_date:
        entries = entries.filter(txn_date__gte=from_date)
    if to_date:
        entries = entries.filter(txn_date__lte=to_date)
    if not from_date and not to_date:
        entries = month_filter.apply(entries, field="txn_date")

    # Oldest first: a running balance read newest-first counts backwards.
    entries = entries.order_by("txn_date", "id")

    # Everything before the range still happened, so the running column starts
    # where the drawer actually stood — not at zero. Whether the range came
    # from the month filter or from explicit from/to, the same "everything
    # earlier still counts" rule applies — an undeposited float from last
    # month rolls forward into this month's opening balance automatically.
    if from_date:
        opening = _cash_drawer_balance(
            CashDrawer.objects.filter(txn_date__lt=from_date)
        )
    elif not month_filter.is_all_time:
        opening = _cash_drawer_balance(
            CashDrawer.objects.filter(txn_date__lt=month_filter.start)
        )
    else:
        opening = ZERO

    rows, total_in, total_out, running = cash_drawer_rows(entries, opening)

    # The rows are paginated, the arithmetic above is not. Every row's running
    # balance depends on every row before it, and opening/closing/totals
    # describe the whole filtered range — so the sums are taken over all of it
    # and only the display is cut into pages. Slicing the queryset instead
    # would restart the running balance at each page and make the column lie.
    #
    # Reversed only now, after each row already has its running balance: the
    # log reads newest-first, but that's purely a display order — the figures
    # themselves (and the actual drawer balance) are exactly what they were
    # computed as above, oldest-first.
    non_cash_total = sum((row["non_cash"] for row in rows), ZERO)
    rows.reverse()

    # Fifty to a page, not the usual twenty-five: the drawer takes a row for
    # every cash bill, so its log is long, and it is read as a run of figures
    # down the running-balance column rather than scanned for a single row.
    page_obj = _paginate(request, rows, settings.PAGINATE_BY_REPORTS)

    return render(
        request,
        "core/cash_drawer.html",
        {
            "form": out_form,
            "in_form": in_form,
            "edit_form": edit_form,
            "edit_entry": edit_entry,
            "adjust_form": adjust_form,
            # The drawer as it stands now, whatever the filter shows.
            "balance": balance,
            # Scoped to the viewed month so the account tiles reset each month.
            "senovka_banked": _account_banked(
                CashTransfer.Account.SENOVKA, month_filter
            ),
            "page_obj": page_obj,
            "rows": page_obj.object_list,
            "opening": opening,
            "closing": running,
            "total_in": total_in,
            "total_out": total_out,
            "non_cash_total": non_cash_total,
            "from_date": from_date,
            "to_date": to_date,
            "month_filter": month_filter,
            # The opening is a *carry-forward* whenever the current view is
            # scoped by month or a from-date — the template surfaces it as
            # such so the operator can see undeposited cash from earlier
            # rolling into this scope.
            "carried_forward": (
                opening if (not month_filter.is_all_time or from_date) else ZERO
            ),
            "is_filtered": bool(
                from_date or to_date or not month_filter.is_all_time
            ),
            "kind_choices": CashDrawerOutForm.KIND_CHOICES,
        },
    )


@login_required
def cash_drawer_excel(request):
    """Download the cash drawer log as an .xlsx, honouring the same date
    filters as the drawer page.

    Same running-balance / totals arithmetic as the page, so the sheet reads
    as a printable copy of what is on screen — including the opening balance
    row when a date range is applied.
    """
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))
    month_filter = get_month_filter(request)

    entries = CashDrawer.objects.select_related("bill", "bill__customer", "payment", "payment__customer", "payment__settlement", "payment__settlement__customer").prefetch_related("payment__cheques")
    if from_date:
        entries = entries.filter(txn_date__gte=from_date)
    if to_date:
        entries = entries.filter(txn_date__lte=to_date)
    if not from_date and not to_date:
        entries = month_filter.apply(entries, field="txn_date")
    entries = entries.order_by("txn_date", "id")

    if from_date:
        opening = _cash_drawer_balance(
            CashDrawer.objects.filter(txn_date__lt=from_date)
        )
    elif not month_filter.is_all_time:
        opening = _cash_drawer_balance(
            CashDrawer.objects.filter(txn_date__lt=month_filter.start)
        )
    else:
        opening = ZERO

    wb = Workbook()
    ws = wb.active
    ws.title = "Cash Drawer"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    right = Alignment(horizontal="right")
    center = Alignment(horizontal="center")

    ws["A1"] = "Senovka Plastics — Cash Drawer Log"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:F1")

    ws["A2"] = "From"
    ws["A2"].font = Font(bold=True)
    ws["B2"] = from_date.strftime("%d %b %Y") if from_date else "—"
    ws["C2"] = "To"
    ws["C2"].font = Font(bold=True)
    ws["D2"] = to_date.strftime("%d %b %Y") if to_date else "—"
    ws["E2"] = "Generated"
    ws["E2"].font = Font(bold=True)
    ws["F2"] = timezone.localtime().strftime("%d %b %Y %H:%M")

    HEADERS = ["Date", "Description", "In (+)", "Out (−)", "Running Balance", "Source"]
    header_row = 4
    for idx, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center

    row = header_row + 1

    # Opening balance line — only when a range is applied. Everything before
    # the range still happened, so the running column starts where the drawer
    # actually stood.
    if from_date:
        ws.cell(row=row, column=1, value=from_date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=2, value="Opening balance").font = Font(italic=True)
        c = ws.cell(row=row, column=5, value=float(opening))
        c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)
        row += 1

    display_rows, total_in, total_out, running = cash_drawer_rows(entries, opening)
    for display in display_rows:
        entry = display["entry"]
        is_in = display["is_in"]
        running = display["running"]
        desc = display["description"] + "\n" + "\n".join(f"{s.reference} · {s.method_label} · Note: {s.note} · Notice: {s.notice} · {s.bank_name} {s.bank_reference}" for s in display["settlements"])
        source = "; ".join(f"Drawer #{item.pk}" for item in display["source_entries"])
        for settlement in display["settlements"]:
            desc += "\n" + "; ".join(f"Cheque {c.cheque_no} / {c.bank_name} / {c.get_status_display()} / {c.amount}" for c in settlement.cheque_records)

        ws.cell(row=row, column=1, value=entry.txn_date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=2, value=desc)

        if is_in:
            c = ws.cell(row=row, column=3, value=float(display["cash_in"] if is_in else display["cash_out"]))
            c.number_format = "#,##0.00"; c.alignment = right
        else:
            c = ws.cell(row=row, column=4, value=float(display["cash_in"] if is_in else display["cash_out"]))
            c.number_format = "#,##0.00"; c.alignment = right

        c = ws.cell(row=row, column=5, value=float(running))
        c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)

        ws.cell(row=row, column=6, value=source).alignment = center
        row += 1

    # Totals + closing balance.
    row += 1
    ws.cell(row=row, column=2, value="Totals").font = Font(bold=True)
    c = ws.cell(row=row, column=3, value=float(total_in))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)
    c = ws.cell(row=row, column=4, value=float(total_out))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)
    row += 1
    ws.cell(row=row, column=2, value="Closing balance").font = Font(bold=True)
    c = ws.cell(row=row, column=5, value=float(running))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)

    ws.freeze_panes = f"A{header_row + 1}"

    widths = {"A": 12, "B": 42, "C": 14, "D": 14, "E": 16, "F": 18}
    for letter, width in widths.items():
        ws.column_dimensions[letter].width = width

    today = timezone.localdate()
    stamp = today.strftime("%Y-%m-%d")

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="cash_drawer_{stamp}.xlsx"'
    )
    return response


@login_required
def cash_drawer(request):
    form = CashDrawerOutForm(
        request.POST or None,
        drawer_balance=_cash_drawer_balance(),
        initial={"txn_date": timezone.localdate()},
    )
    if request.method == "POST":
        if form.is_valid():
            entry = form.save()
            messages.success(
                request,
                f"{entry.reason} — {entry.amount:,.2f} out of the drawer. "
                f"{_cash_drawer_balance():,.2f} left.",
            )
            return redirect("core:cash_drawer")
        messages.error(request, "That entry couldn't be saved — see the form.")

    return _cash_drawer_page(request, form)


@require_POST
@login_required
def cash_drawer_insert(request):
    """Record cash coming into the drawer by hand.

    Mirror of `cash_drawer` for the OUT form. On success the running
    balance updates immediately (it is summed live from the CashDrawer
    rows on the next render). On failure the page comes back with the
    Insert modal's bound form so the operator can fix it in place.
    """
    form = CashDrawerInForm(request.POST)
    if form.is_valid():
        with transaction.atomic():
            entry = form.save()
        messages.success(
            request,
            f"{entry.reason} — {entry.amount:,.2f} into the drawer. "
            f"Balance: {_cash_drawer_balance():,.2f}.",
        )
        return redirect("core:cash_drawer")

    messages.error(request, "That insert couldn't be saved — see the form.")
    # Re-render the whole page so the Insert modal opens on the errors,
    # matching how cash_drawer_edit handles a failed edit.
    return _cash_drawer_page(
        request,
        CashDrawerOutForm(drawer_balance=_cash_drawer_balance()),
        in_form=form,
    )


@require_POST
@task_permission_required
def cash_drawer_adjust(request):
    """Correct the drawer to match a physical cash count.

    Super admin only — this writes a row sized to make the live-summed
    balance equal whatever was actually counted, rather than a plain in/out
    entry anyone can already make. Wrapped in a transaction so the balance
    read and the row it's judged against can't drift if two adjustments land
    at once.
    """
    with transaction.atomic():
        form = CashDrawerAdjustForm(
            request.POST, balance_as_of=_cash_drawer_balance_as_of
        )
        if form.is_valid():
            entry = form.save()
            messages.success(
                request,
                f"Drawer adjusted {'up' if entry.txn_type == CashDrawer.TxnType.IN else 'down'} "
                f"by {entry.amount:,.2f} as of {entry.txn_date:%d %b %Y}. "
                f"Balance: {_cash_drawer_balance():,.2f}.",
            )
            return redirect("core:cash_drawer")

    messages.error(request, "That adjustment couldn't be saved — see the form.")
    return _cash_drawer_page(
        request,
        CashDrawerOutForm(drawer_balance=_cash_drawer_balance()),
        adjust_form=form,
    )


def _drawer_balance_without(entry):
    """The drawer as it would stand if `entry` had never been written.

    What an edited entry has to be judged against: raising a 500 withdrawal to
    5000 is only affordable if the original 500 is put back first.
    """
    return _cash_drawer_balance(CashDrawer.objects.exclude(pk=entry.pk))


@login_required
def cash_drawer_edit(request, pk):
    entry = get_object_or_404(CashDrawer, pk=pk)
    if not _is_manual(entry):
        messages.error(
            request,
            f"That entry came from Bill #{entry.bill_id} and is part of its "
            f"payment. Edit the bill instead.",
        )
        return redirect("core:cash_drawer")

    # The form lives in a modal on the list, so there is nothing to GET.
    if request.method != "POST":
        return redirect("core:cash_drawer")

    form = CashDrawerEditForm(
        request.POST,
        instance=entry,
        drawer_balance=_drawer_balance_without(entry),
    )
    if form.is_valid():
        edited = form.save(commit=False)
        edited.edited_at = timezone.now()
        edited.edited_by = request.user
        edited.save()

        messages.success(
            request,
            f"The {edited.txn_date:%d %b %Y} entry was updated. "
            f"The drawer now holds {_cash_drawer_balance():,.2f}.",
        )
        return redirect("core:cash_drawer")

    # Straight back to the list with the modal open on the errors, rather than
    # a redirect that would throw away what was typed.
    messages.error(request, "That correction couldn't be saved — see the form.")
    return _cash_drawer_page(
        request, CashDrawerOutForm(drawer_balance=_cash_drawer_balance()), form, entry
    )


@require_POST
@login_required
def cash_drawer_delete(request, pk):
    entry = get_object_or_404(CashDrawer, pk=pk)
    if not _is_manual(entry):
        messages.error(
            request,
            f"That entry came from Bill #{entry.bill_id} and is part of its "
            f"payment. Delete the bill instead.",
        )
        return redirect("core:cash_drawer")

    label = f"{entry.get_txn_type_display()} of {entry.amount:,.2f} on {entry.txn_date:%d %b %Y}"
    # No balance to reverse: nothing stores the drawer total — every figure on
    # the page is summed from the rows on each render, so a row that is gone is
    # simply no longer counted.
    entry.delete()

    messages.success(
        request,
        f"{label} was deleted. The drawer now holds {_cash_drawer_balance():,.2f}.",
    )
    return redirect("core:cash_drawer")


# ----------------------------------------------------------- supplier bills
# The mirror of a sales bill: stock comes in and the balance moves the other
# way. A positive balance is what we owe them.


class SupplierBillError(BillError):
    """A reason to roll the save back, worded for the operator.

    Subclasses BillError because the two paths share their parsing helpers —
    _decimal raises BillError, and a supplier bill has to catch that as readily
    as its own complaints rather than let it escape as a 500.
    """


def _supplier_products():
    """Everything a supplier bill may receive, for the line dropdown."""
    return [
        {
            "id": product.pk,
            "name": product.name,
            "size": product.size,
            "label": str(product),
            "default_price": f"{product.default_price:.2f}",
        }
        for product in Product.objects.filter(is_active=True).order_by("name", "size")
    ]


def _read_supplier_lines(payload):
    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list) or not raw_lines:
        raise SupplierBillError("Add at least one product line.")

    products = {
        product.pk: product
        for product in Product.objects.filter(
            pk__in=[raw.get("product_id") for raw in raw_lines if isinstance(raw, dict)]
        )
    }

    items = []
    seen = set()
    for raw in raw_lines:
        if not isinstance(raw, dict):
            raise SupplierBillError(MALFORMED)

        product = products.get(raw.get("product_id"))
        if product is None:
            raise SupplierBillError("A product on this bill no longer exists.")
        if product.pk in seen:
            raise SupplierBillError(f"{product} is on the bill twice.")
        seen.add(product.pk)

        qty = _decimal(raw.get("qty"), "Quantity", 3)
        if qty <= ZERO:
            raise SupplierBillError(f"Quantity for {product} must be above 0.")
        unit_price = _decimal(raw.get("unit_price"), "Unit price", 2)

        # Recomputed: a line total off the browser is a number someone typed.
        line_total = (qty * unit_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        items.append(
            {
                "product": product,
                "qty": qty,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return items


def _reverse_supplier_bill(bill):
    """Undo a supplier bill: stock back out, and the debt to them cancelled.

    Guarded, because received stock may already have been sold on. Taking it
    back out regardless would leave a product holding a negative quantity, and
    that product then vanishes from every sales screen.

    Also guarded against a bill that already has payments recorded against
    it — editing or deleting the purchase underneath money that has already
    gone out the door would leave those Payment/Cheque/CashDrawer rows
    pointing at a bill whose total no longer matches what they were paid
    against. The operator has to undo the payments first (there's no
    payment-reversal flow yet, same as the sales side has none either).
    """
    if bill.paid_amount > ZERO or bill.payment_discount_amount > ZERO:
        settled = bill.paid_amount + bill.payment_discount_amount
        raise SupplierBillError(
            f"{settled:.2f} has already been paid or discounted against this bill — "
            "it can't be edited or deleted until that's sorted out first."
        )
    for item in bill.items.all():
        moved = Product.objects.filter(
            pk=item.product_id, qty__gte=item.qty
        ).update(qty=F("qty") - item.qty)
        if not moved:
            product = Product.objects.get(pk=item.product_id)
            raise SupplierBillError(
                f"Can't reverse {product}: {item.qty:.3f} was received but only "
                f"{product.qty:.3f} is left, so some of it has been sold on."
            )

    Customer.objects.filter(pk=bill.supplier_id).update(
        balance=F("balance") - bill.total_amount
    )
    bill.items.all().delete()


def _read_supplier_bill_date(raw):
    """The purchase date off a new supplier bill's payload.

    The form pre-fills today, so a missing value means an older client and
    falls back to today. A date in the future is refused: goods that have
    not arrived cannot be on the shelf or owed for yet.
    """
    text = str(raw or "").strip()
    if not text:
        return timezone.localdate()
    purchase_date = _parse_date(text)
    if purchase_date is None:
        raise SupplierBillError("Enter a valid purchase date.")
    if purchase_date > timezone.localdate():
        raise SupplierBillError("Purchase date can't be in the future.")
    return purchase_date


def _write_supplier_bill(bill, payload):
    supplier = Customer.objects.filter(
        pk=payload.get("supplier_id"), is_supplier=True
    ).first()
    if supplier is None:
        raise SupplierBillError("Choose a supplier.")

    items = _read_supplier_lines(payload)
    raw_total = sum((item["line_total"] for item in items), ZERO)

    # Same whole-rupee rounding as a sales bill — see _round_to_whole. The
    # rounded figure is what we owe the supplier and what moves their
    # balance; raw_total/round_off are kept only so the bill can display the
    # pre-rounding math.
    total = _round_to_whole(raw_total)
    round_off = total - raw_total

    # 1. header. A new bill takes the purchase date from the form (today
    # unless changed); an edit keeps the date the goods actually arrived.
    bill.supplier = supplier
    if bill.pk is None:
        bill.bill_date = _read_supplier_bill_date(payload.get("bill_date"))
    bill.total_amount = total
    bill.raw_total_amount = raw_total
    bill.round_off_amount = round_off
    # A fresh write — new or edited — starts with nothing paid on it.
    # _reverse_supplier_bill refuses to run at all once a payment exists, so
    # this only ever runs from a paid_amount of zero.
    bill.paid_amount = ZERO
    bill.status = SupplierBill.Status.UNPAID
    bill.notes = str(payload.get("notes") or "").strip()
    bill.save()

    # 2. lines, and the stock they bring in
    for item in items:
        SupplierBillItem.objects.create(
            supplier_bill=bill,
            product=item["product"],
            qty=item["qty"],
            unit_price=item["unit_price"],
            line_total=item["line_total"],
        )
        Product.objects.filter(pk=item["product"].pk).update(qty=F("qty") + item["qty"])

    # 3. we owe them the lot. Positive is credit in their favour, so the sign
    # runs opposite to a sales bill. F() so a concurrent move is adjusted, not
    # overwritten.
    Customer.objects.filter(pk=supplier.pk).update(balance=F("balance") + total)

    return bill


@transaction.atomic
def _save_supplier_bill(payload):
    return _write_supplier_bill(SupplierBill(), payload)


@transaction.atomic
def _update_supplier_bill(bill, payload, user):
    previous_total = bill.total_amount
    _reverse_supplier_bill(bill)
    bill = _write_supplier_bill(bill, payload)
    # Same transaction as the rewrite, so a refused edit leaves no note.
    SupplierBillEditAudit.objects.create(
        supplier_bill=bill,
        edit_date=timezone.localdate(),
        previous_total=previous_total,
        new_total=bill.total_amount,
        created_by=user,
    )
    return bill


def _supplier_bill_payload(request):
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _refresh_supplier_bill_status(bill):
    """Set `bill.status` from what has now been paid — the money-out mirror
    of _refresh_bill_status. Cash/cheque payments and recorded discounts both
    settle the bill; the discount stays distinct from the actual money paid.
    """
    if bill.status == SupplierBill.Status.CANCELLED:
        return
    if bill.paid_amount + bill.payment_discount_amount >= bill.total_amount:
        new_status = SupplierBill.Status.PAID
    elif bill.paid_amount + bill.payment_discount_amount > ZERO:
        new_status = SupplierBill.Status.PARTIAL
    else:
        new_status = SupplierBill.Status.UNPAID
    if new_status != bill.status:
        SupplierBill.objects.filter(pk=bill.pk).update(status=new_status)
        bill.status = new_status


def _record_supplier_payments(bill, supplier, parts, when=None):
    """Payment rows for money paid OUT to a supplier — the mirror of
    _record_payments.

    `bill` is the SupplierBill being paid, or None for a detached payment
    against the supplier's account with no specific bill behind it (an
    overpayment's spillover, mirroring how a detached customer settlement
    works).

    Cash paid from the physical till draws the drawer down (CashDrawer OUT) —
    same shape as a sales-side cash entry, just the other direction. Cash
    paid straight out of a bank account never touches the till at all, so it
    gets a CashTransfer row for the record and no CashDrawer entry — unlike
    the sales side's paired IN+TRANSFER, there's no physical cash here to
    net back out.
    """
    now = timezone.now()
    payments = []
    if when is None:
        when = bill.bill_date if bill is not None else timezone.localdate()

    if bill is not None:
        source_label = f"Supplier Bill #{bill.pk}"
    else:
        who = supplier.name if supplier is not None else "supplier settlement"
        source_label = f"Supplier settlement · {who}"

    if parts["cash"] > ZERO:
        payment = Payment.objects.create(
            supplier_bill=bill,
            customer=supplier if bill is None else None,
            method=Payment.Method.CASH,
            amount=parts["cash"],
            account=parts["cash_account"],
            paid_at=now,
        )
        payments.append(payment)
        if parts["cash_account"]:
            CashTransfer.objects.create(
                payment=payment,
                to_account=parts["cash_account"],
                amount=parts["cash"],
                transferred_at=now,
            )
        else:
            CashDrawer.objects.create(
                txn_date=when,
                txn_type=CashDrawer.TxnType.OUT,
                amount=parts["cash"],
                reason=f"{source_label} cash",
                supplier_bill=bill,
                payment=payment,
            )

    for cheque in parts["cheques"]:
        payment = Payment.objects.create(
            supplier_bill=bill,
            customer=supplier if bill is None else None,
            method=Payment.Method.CHEQUE,
            amount=cheque["amount"],
            paid_at=now,
        )
        payments.append(payment)
        Cheque.objects.create(
            payment=payment,
            supplier_bill=bill,
            customer=supplier,
            cheque_no=cheque["cheque_no"],
            bank_name=cheque["bank_name"],
            branch=cheque["branch"],
            acc_no=cheque["acc_no"],
            amount=cheque["amount"],
            received_date=cheque["received_date"],
            maturity_date=cheque["maturity_date"],
        )
    return payments


def _allocate_supplier_bill_payment(
    bill, cash, cash_account, cheques, when=None, discount_amount=ZERO,
    discount_percent=ZERO, discount_reason="", actor=None,
):
    """Apply one lump payment to a single supplier bill, spilling any excess
    into a detached credit against the supplier.

    The single-bill counterpart of _allocate_settlement: there is exactly
    one bill in play here (the one the operator opened Make Payment from),
    so there is no FIFO fan-out across bills. Order of operations:

      1. Cash, up to the bill's remaining balance.
      2. Cheques, each attached whole to the bill while it still owes
         anything.
      3. Spillover — whatever is left over once the bill is fully covered
         (extra cash, or a whole cheque that arrived after the bill was
         already settled) lands as a detached payment against the
         supplier's account, same as an overpayment does on the customer
         side.
      4. Customer.balance (the supplier's account) falls by the whole lump —
         opposite sign to the sales side, because a positive balance here is
         what we owe them.

    Must run inside a transaction — a half-applied payment would leave
    Payment rows the bill's paid_amount never counted.
    """
    remaining = bill.remaining_balance
    cash_left = cash
    bill_cash = ZERO
    bill_cheques = []
    spillover_cheques = []

    # --- cash, up to what the bill still owes ---
    if cash_left > ZERO and remaining > ZERO:
        bill_cash = min(cash_left, remaining)
        remaining -= bill_cash
        cash_left -= bill_cash

    # --- cheques, each whole, while the bill still owes ---
    for cheque in cheques:
        if remaining > ZERO:
            bill_cheques.append(cheque)
            remaining -= cheque["amount"]
        else:
            spillover_cheques.append(cheque)

    bill_total = bill_cash + sum((c["amount"] for c in bill_cheques), ZERO)
    if bill_total > ZERO:
        parts = {"cash": bill_cash, "cash_account": cash_account, "cheques": bill_cheques}
        bill_payments = _record_supplier_payments(
            bill, bill.supplier, parts, when=when
        )
        SupplierBill.objects.filter(pk=bill.pk).update(
            paid_amount=F("paid_amount") + bill_total
        )
        if discount_amount > ZERO:
            SupplierBill.objects.filter(pk=bill.pk).update(
                payment_discount_amount=F("payment_discount_amount") + discount_amount
            )
            SupplierBillPaymentDiscount.objects.create(
                supplier_bill=bill,
                payment=bill_payments[0],
                amount=discount_amount,
                percent=discount_percent,
                reason=discount_reason,
                applied_by=actor,
            )

    # --- spillover into a detached payment against the supplier ---
    if cash_left > ZERO or spillover_cheques:
        parts = {
            "cash": cash_left,
            "cash_account": cash_account,
            "cheques": spillover_cheques,
        }
        _record_supplier_payments(None, bill.supplier, parts, when=when)

    cheque_total = sum((c["amount"] for c in cheques), ZERO)
    total_paid = cash + cheque_total

    # The supplier's balance falls by the whole lump — opposite direction to
    # a customer settlement, since a positive balance here is what we owe
    # them, not what they owe us.
    Customer.objects.filter(pk=bill.supplier_id).update(
        balance=F("balance") - total_paid - discount_amount
    )

    bill.refresh_from_db()
    _refresh_supplier_bill_status(bill)

    return {
        "bill_paid": bill_total,
        "total_paid": total_paid,
        "discount": discount_amount,
    }


@require_POST
@login_required
def supplier_quick_create(request):
    """Create a supplier without leaving the bill form."""
    form = SupplierQuickForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"success": False, "errors": form.errors}, status=400)

    supplier = form.save()
    return JsonResponse(
        {"success": True, "supplier": {"id": supplier.pk, "name": supplier.name}}
    )


@require_POST
@login_required
def product_quick_create(request):
    """Create a product without leaving the bill form."""
    form = ProductQuickForm(request.POST)
    if not form.is_valid():
        return JsonResponse({"success": False, "errors": form.errors}, status=400)

    product = form.save()
    return JsonResponse(
        {
            "success": True,
            "product": {
                "id": product.pk,
                "name": product.name,
                "size": product.size,
                "label": str(product),
                "default_price": f"{product.default_price:.2f}",
            },
        }
    )


def _supplier_bill_form_context(request, bill=None):
    return {
        "bill": bill,
        "suppliers": Customer.objects.filter(is_supplier=True),
        "products_json": _supplier_products(),
        "categories": Category.objects.all(),
        "product_form": ProductQuickForm(),
        "supplier_form": SupplierQuickForm(),
        "is_edit": bill is not None,
        "today": timezone.localdate(),
        "save_url": (
            reverse("core:supplier_bill_edit", args=[bill.pk])
            if bill
            else reverse("core:supplier_bill_create")
        ),
        "initial": (
            {
                "supplier_id": bill.supplier_id,
                "lines": [
                    {
                        "product_id": item.product_id,
                        "qty": f"{item.qty:.3f}".rstrip("0").rstrip("."),
                        "unit_price": f"{item.unit_price:.2f}",
                    }
                    for item in bill.items.all()
                ],
                "notes": bill.notes,
            }
            if bill
            else None
        ),
    }


@login_required
def supplier_bill_create(request):
    if request.method == "POST":
        payload = _supplier_bill_payload(request)
        if payload is None:
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)
        try:
            bill = _save_supplier_bill(payload)
        except BillError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        messages.success(
            request, f"Supplier bill #{bill.pk} for {bill.supplier.name} was saved."
        )
        return JsonResponse(
            {
                "success": True,
                "redirect": reverse("core:supplier_bill_detail", args=[bill.pk]),
            }
        )

    return render(
        request, "core/supplier_bill_create.html", _supplier_bill_form_context(request)
    )


@login_required
def supplier_bill_edit(request, pk):
    bill = get_object_or_404(SupplierBill.objects.select_related("supplier"), pk=pk)

    if request.method == "POST":
        payload = _supplier_bill_payload(request)
        if payload is None:
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)
        try:
            bill = _update_supplier_bill(bill, payload, request.user)
        except BillError as exc:
            # Atomic, so the reversal it began is undone with it.
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        messages.success(request, f"Supplier bill #{bill.pk} was updated.")
        return JsonResponse(
            {
                "success": True,
                "redirect": reverse("core:supplier_bill_detail", args=[bill.pk]),
            }
        )

    return render(
        request, "core/supplier_bill_edit.html", _supplier_bill_form_context(request, bill)
    )


@require_POST
@task_permission_required
def supplier_bill_delete(request, pk):
    bill = get_object_or_404(SupplierBill.objects.select_related("supplier"), pk=pk)
    label = f"Supplier bill #{bill.pk}"
    supplier = bill.supplier.name

    try:
        with transaction.atomic():
            _reverse_supplier_bill(bill)
            bill.delete()
    except BillError as exc:
        messages.error(request, f"Cannot delete {label} — {exc}")
        return redirect("core:supplier_bill_detail", pk=pk)

    messages.success(request, f"{label} for {supplier} was deleted and reversed.")
    return redirect("core:supplier_bill_list")


@login_required
def supplier_bill_pay(request, pk):
    """Pay a supplier bill — the money-out mirror of customer_settle.

    Same Cash / Cheque / Mixed form, same _allocate_* plumbing, just scoped
    to one bill instead of fanned out across a customer's whole account:
    Make Payment always starts from a specific bill, so there is exactly one
    bill to apply the payment to first, with any excess spilling onto the
    supplier's account as credit exactly like an overpaid settlement does.

    Refused for:
      - cancelled or draft bills: nothing to pay against yet, or ever.
      - bills already fully paid.
    """
    bill = get_object_or_404(
        SupplierBill.objects.select_related("supplier"), pk=pk
    )

    if bill.status == SupplierBill.Status.CANCELLED:
        messages.error(request, "Cancelled bills can't take a payment.")
        return redirect("core:supplier_bill_detail", pk=pk)
    if bill.status == SupplierBill.Status.DRAFT:
        messages.error(request, "Finish the bill before paying it.")
        return redirect("core:supplier_bill_detail", pk=pk)
    if bill.remaining_balance <= ZERO:
        messages.info(request, f"Supplier bill #{bill.pk} is already fully paid.")
        return redirect("core:supplier_bill_detail", pk=pk)

    form = SupplierBillPaymentForm(
        request.POST or None,
        customer=bill.supplier,
        remaining_balance=bill.remaining_balance,
    )

    if request.method == "POST" and form.is_valid():
        data = form.cleaned_data
        cash = data["_cash_amount"]
        account = data.get("cash_account") or ""
        cheques = form.parsed_cheques
        total_paid = data["_total_paid"]
        discount_amount = data["_discount_amount"]
        remaining_before = bill.remaining_balance

        with transaction.atomic():
            _allocate_supplier_bill_payment(
                bill,
                cash,
                account,
                cheques,
                discount_amount=discount_amount,
                discount_percent=data["_discount_percent"],
                discount_reason=data["discount_reason"],
                actor=request.user,
            )

        excess = total_paid - remaining_before
        if discount_amount > ZERO:
            messages.success(
                request,
                f"Recorded {total_paid:,.2f} paid and {discount_amount:,.2f} "
                f"discount against Supplier Bill #{bill.pk}. "
                f"Remaining: {bill.remaining_balance:,.2f}.",
            )
        elif excess > ZERO:
            messages.success(
                request,
                f"Paid off Supplier Bill #{bill.pk} ({remaining_before:,.2f}). "
                f"{excess:,.2f} kept as credit on {bill.supplier.name}'s account.",
            )
        else:
            messages.success(
                request,
                f"Recorded {total_paid:,.2f} against Supplier Bill #{bill.pk}. "
                f"Remaining: {bill.remaining_balance:,.2f}.",
            )
        return redirect("core:supplier_bill_detail", pk=bill.pk)

    if request.method == "POST":
        messages.error(request, f"Payment not saved: {form.first_error()}")

    return render(
        request,
        "core/supplier_bill_pay.html",
        {
            "bill": bill,
            "form": form,
            "account_choices": CASH_ACCOUNT_CHOICES,
        },
    )


@login_required
def supplier_bill_detail(request, pk):
    bill = get_object_or_404(
        SupplierBill.objects.select_related("supplier").annotate(
            item_count=Count("items")
        ),
        pk=pk,
    )
    payments = Payment.objects.filter(supplier_bill=bill).prefetch_related(
        "cheques", "transfers", "drawer_entries"
    )
    payment_discounts = bill.payment_discounts.select_related(
        "payment", "applied_by", "reversed_by"
    )
    return render(
        request,
        "core/supplier_bill_detail.html",
        {
            "bill": bill,
            "items": bill.items.select_related("product"),
            "payments": payments,
            "payment_discounts": payment_discounts,
        },
    )


def _filtered_supplier_bills(request):
    """The supplier-bill queryset plus the filter values behind it — shared
    by the list page and its Excel export so the download always matches
    whatever the operator is looking at, the same way _filtered_bills does
    for sales bills."""
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    supplier_id = request.GET.get("supplier", "").strip()
    selected_supplier = int(supplier_id) if supplier_id.isdigit() else None

    status = request.GET.get("status", "").strip()
    if status not in {value for value, _ in SupplierBill.Status.choices}:
        status = ""

    # order_by repeats SupplierBill.Meta.ordering, which the annotate() below
    # would otherwise drop — see _bills_with_counts.
    bills = (
        SupplierBill.objects.select_related("supplier")
        .annotate(item_count=Count("items"))
        .order_by("-bill_date", "-id")
    )
    if from_date:
        bills = bills.filter(bill_date__gte=from_date)
    if to_date:
        bills = bills.filter(bill_date__lte=to_date)
    if selected_supplier:
        bills = bills.filter(supplier_id=selected_supplier)
    if status:
        bills = bills.filter(status=status)

    return bills, from_date, to_date, selected_supplier, status


@login_required
def supplier_bill_list(request):
    bills, from_date, to_date, selected_supplier, status = _filtered_supplier_bills(request)
    page_obj = _paginate(request, bills)

    return render(
        request,
        "core/supplier_bill_list.html",
        {
            "page_obj": page_obj,
            "bills": page_obj.object_list,
            "suppliers": Customer.objects.filter(is_supplier=True),
            "from_date": from_date,
            "to_date": to_date,
            "selected_supplier": selected_supplier,
            "status": status,
            "statuses": SupplierBill.Status.choices,
            "is_filtered": bool(
                from_date or to_date or selected_supplier or status
            ),
        },
    )


@login_required
def supplier_bill_list_excel(request):
    """Download the currently filtered supplier bills as an .xlsx — the
    supplier-side mirror of bill_list_excel."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    bills, _, _, _, _ = _filtered_supplier_bills(request)

    wb = Workbook()
    ws = wb.active
    ws.title = "Supplier Bills"

    headers = [
        "Bill No",
        "Date",
        "Supplier Name",
        "Status",
        "Total Amount",
        "Paid Amount",
        "Remaining Balance",
    ]

    header_font = Font(bold=True)
    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_num, value=header)
        cell.font = header_font

    total_amount_sum = Decimal("0.00")
    paid_amount_sum = Decimal("0.00")
    remaining_sum = Decimal("0.00")

    row = 2
    for bill in bills:
        total_amount = bill.total_amount
        paid_amount = bill.paid_amount
        remaining = bill.remaining_balance

        total_amount_sum += total_amount
        paid_amount_sum += paid_amount
        remaining_sum += remaining

        ws.cell(row=row, column=1, value=f"#{bill.pk:04d}")
        ws.cell(row=row, column=2, value=bill.bill_date.strftime("%Y-%m-%d") if bill.bill_date else "")
        ws.cell(row=row, column=3, value=bill.supplier.name)
        ws.cell(row=row, column=4, value=bill.get_status_display())
        ws.cell(row=row, column=5, value=float(total_amount))
        ws.cell(row=row, column=6, value=float(paid_amount))
        ws.cell(row=row, column=7, value=float(remaining))
        row += 1

    # Totals row
    ws.cell(row=row, column=4, value="Totals:")
    ws.cell(row=row, column=4).font = header_font

    total_cell = ws.cell(row=row, column=5, value=float(total_amount_sum))
    total_cell.font = header_font

    paid_cell = ws.cell(row=row, column=6, value=float(paid_amount_sum))
    paid_cell.font = header_font

    remaining_cell = ws.cell(row=row, column=7, value=float(remaining_sum))
    remaining_cell.font = header_font

    for col_letter, width in {"A": 12, "B": 12, "C": 26, "D": 16, "E": 16, "F": 16, "G": 18}.items():
        ws.column_dimensions[col_letter].width = width

    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = 'attachment; filename="supplier_bills.xlsx"'
    wb.save(response)
    return response


# ------------------------------------------------------------- production
# Stock made in-house. The only other thing that puts stock on the shelf is a
# supplier bill; everything else takes it off.


class ProductionError(BillError):
    """A reason to roll the save back, worded for the operator.

    Subclasses BillError so the shared _decimal parser's complaints are caught
    here too rather than escaping as a 500.
    """


def _move_stock(product, delta):
    """Apply a signed change to a product's stock.

    Guarded downwards: correcting or removing production takes stock back off
    the shelf, and it may already have been sold. Letting a product hold a
    negative quantity would drop it out of every sales screen, which filters on
    qty > 0.
    """
    if delta >= ZERO:
        Product.objects.filter(pk=product.pk).update(qty=F("qty") + delta)
        return

    needed = -delta
    moved = Product.objects.filter(pk=product.pk, qty__gte=needed).update(
        qty=F("qty") - needed
    )
    if not moved:
        product.refresh_from_db()
        raise ProductionError(
            f"Can't take {needed:.3f} back off {product} — only {product.qty:.3f} "
            f"is left, so some of it has been sold."
        )


@transaction.atomic
def _save_production(payload):
    """Write one day's production, or none of it."""
    production_date = _parse_date(payload.get("production_date"))
    if production_date is None:
        raise ProductionError("Choose a production date.")
    if production_date > timezone.localdate():
        raise ProductionError("Production can't be dated in the future.")

    raw_lines = payload.get("lines")
    if not isinstance(raw_lines, list):
        raise ProductionError(MALFORMED)

    products = {
        product.pk: product
        for product in Product.objects.filter(
            pk__in=[raw.get("product_id") for raw in raw_lines if isinstance(raw, dict)],
            is_active=True,
        )
    }

    entries = []
    seen = set()
    for raw in raw_lines:
        if not isinstance(raw, dict):
            raise ProductionError(MALFORMED)

        qty = _decimal(raw.get("qty_produced"), "Quantity produced", 3)
        # Only rows with something on them are saved; the rest of the table is
        # just the shelf, sitting there at zero.
        if qty == ZERO:
            continue

        product = products.get(raw.get("product_id"))
        if product is None:
            raise ProductionError("A product on this sheet is no longer available.")
        if product.pk in seen:
            raise ProductionError(f"{product} is on the sheet twice.")
        seen.add(product.pk)

        # Required on any row that produced something — a quantity with nothing
        # to explain it is what the reason field exists to prevent. Rows left at
        # zero were skipped above and are never asked for one.
        reason = str(raw.get("reason") or "").strip()
        if not reason:
            raise ProductionError(f"Give a reason for the {product} production.")
        if len(reason) > 500:
            raise ProductionError(
                f"The reason for {product} is too long — keep it under 500 characters."
            )

        entries.append((product, qty, reason))

    if not entries:
        raise ProductionError("Enter a quantity against at least one product.")

    written = []
    for product, qty, reason in entries:
        # Read inside the transaction: the snapshot has to be the shelf as this
        # entry found it, not as the page rendered it some minutes ago.
        product.refresh_from_db()
        before = product.qty

        written.append(
            ProductionEntry.objects.create(
                product=product,
                production_date=production_date,
                qty_produced=qty,
                reason=reason,
                stock_before=before,
                stock_after=before + qty,
            )
        )
        _move_stock(product, qty)

    return production_date, written


@transaction.atomic
def _update_production(entry, qty, reason, production_date):
    """Correct one entry, moving the shelf by the difference.

    The stored quantity is re-read rather than taken off `entry`: a bound
    ModelForm writes the submitted value onto its instance while validating,
    so by now entry.qty_produced is already the new figure and the difference
    against it would always be zero.
    """
    stored = ProductionEntry.objects.select_related("product").get(pk=entry.pk)
    diff = qty - stored.qty_produced
    _move_stock(stored.product, diff)

    entry.qty_produced = qty
    entry.reason = reason
    entry.production_date = production_date
    # stock_before stays: it is what this entry found, and no correction now
    # changes what was on the shelf then. What it left behind does change.
    entry.stock_after = stored.stock_before + qty
    entry.save(
        update_fields=["qty_produced", "reason", "production_date", "stock_after"]
    )
    return entry


@transaction.atomic
def _delete_production(entry):
    _move_stock(entry.product, -entry.qty_produced)
    entry.delete()


@login_required
def production_create(request):
    if request.method == "POST":
        try:
            payload = json.loads(request.body or b"{}")
        except json.JSONDecodeError:
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({"success": False, "error": MALFORMED}, status=400)

        try:
            production_date, written = _save_production(payload)
        except BillError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        total = sum((entry.qty_produced for entry in written), ZERO)
        messages.success(
            request,
            f"{len(written)} product{'' if len(written) == 1 else 's'} produced on "
            f"{production_date:%d %b %Y} — {total:.3f} in total.",
        )
        return JsonResponse(
            {"success": True, "redirect": reverse("core:production_list")}
        )

    products = Product.objects.select_related("category")
    return render(
        request,
        "core/production_create.html",
        {
            "products": products.filter(is_active=True),
            "today": timezone.localdate(),
        },
    )


@login_required
def production_edit(request, pk):
    entry = get_object_or_404(
        ProductionEntry.objects.select_related("product"), pk=pk
    )

    # The shelf as it stands before any of this is applied, for the read-only
    # panel on the form. Read now: _update_production moves it.
    stock_now = entry.product.qty
    was_qty = entry.qty_produced

    form = ProductionEntryForm(request.POST or None, instance=entry)
    if request.method == "POST" and form.is_valid():
        try:
            _update_production(
                entry,
                form.cleaned_data["qty_produced"],
                form.cleaned_data["reason"],
                form.cleaned_data["production_date"],
            )
        except BillError as exc:
            form.add_error("qty_produced", str(exc))
        else:
            # The stock moved by an F() expression, so the product in memory
            # still holds the figure from before.
            entry.product.refresh_from_db()
            messages.success(
                request,
                f"{entry.product} production on {entry.production_date:%d %b %Y} "
                f"is now {entry.qty_produced:.3f}. Stock is {entry.product.qty:.3f}.",
            )
            return redirect("core:production_list")

    return render(
        request,
        "core/production_edit.html",
        {
            "form": form,
            "entry": entry,
            "stock_now": stock_now,
            # A bound form has already written the submitted qty onto `entry`,
            # so the template can't read the stored one off it.
            "was_qty": was_qty,
        },
    )


@require_POST
@task_permission_required
def production_delete(request, pk):
    entry = get_object_or_404(
        ProductionEntry.objects.select_related("product"), pk=pk
    )
    label = f"{entry.product} on {entry.production_date:%d %b %Y}"

    try:
        _delete_production(entry)
    except BillError as exc:
        messages.error(request, f"Cannot delete {label} — {exc}")
        return redirect("core:production_list")

    messages.success(request, f"Production of {label} was deleted and reversed.")
    return redirect("core:production_list")


@login_required
def production_list(request):
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    product_id = request.GET.get("product", "").strip()
    selected_product = int(product_id) if product_id.isdigit() else None

    entries = ProductionEntry.objects.select_related("product")
    if from_date:
        entries = entries.filter(production_date__gte=from_date)
    if to_date:
        entries = entries.filter(production_date__lte=to_date)
    if selected_product:
        entries = entries.filter(product_id=selected_product)

    # Newest day first, and within a day the order they were entered.
    entries = entries.order_by("-production_date", "id")

    # Grouped here rather than by a second query per day: the rows are already
    # in hand and already in the right order.
    days = []
    for entry in entries:
        if not days or days[-1]["date"] != entry.production_date:
            days.append(
                {
                    "date": entry.production_date,
                    "entries": [],
                    "total_qty": ZERO,
                }
            )
        days[-1]["entries"].append(entry)
        days[-1]["total_qty"] += entry.qty_produced

    for day in days:
        day["product_count"] = len(day["entries"])

    # Paginated by day, not by entry: a day is one row here — the entries sit
    # inside it, behind the expander — and its product_count and total_qty
    # describe the whole day. Splitting one across a page boundary would leave
    # both halves reporting a total that was never produced.
    page_obj = _paginate(request, days)

    return render(
        request,
        "core/production_list.html",
        {
            "page_obj": page_obj,
            "days": page_obj.object_list,
            "products": Product.objects.filter(production_entries__isnull=False).distinct(),
            "from_date": from_date,
            "to_date": to_date,
            "selected_product": selected_product,
            "is_filtered": bool(from_date or to_date or selected_product),
            # Entries across every day the filter matched, not just this page's.
            # The pager counts days, which is what a row is here, so this is the
            # only figure that says how much production that adds up to.
            "entry_count": sum(day["product_count"] for day in days),
        },
    )


@login_required
def ledger_index(request):
    """The sidebar's Customer Ledger entry: pick a customer, get their ledger.

    Choosing one redirects to that customer's own ledger rather than drawing a
    second copy here. One ledger page, one set of date filters, one PDF export
    — two would only be two things to keep in step.
    """
    picked = request.GET.get("customer", "").strip()
    if picked.isdigit() and Customer.objects.filter(pk=picked).exists():
        return redirect("core:customer_ledger", pk=int(picked))

    query = request.GET.get("q", "").strip()
    customers = Customer.objects.annotate(
        owed=Case(
            When(balance__lt=0, then=Value(0) - F("balance")),
            default=Value(ZERO),
            output_field=MONEY,
        )
    )
    if query:
        customers = customers.filter(name__icontains=query)

    return render(
        request,
        "core/ledger_index.html",
        {
            # Biggest debt first: the accounts most likely to be looked up.
            "customers": customers.order_by("-owed", "name"),
            "query": query,
            "total_count": Customer.objects.count(),
        },
    )


# -------------------------------------------------------------- sales report
# Read-only. Every figure is derived from bills and their payments, so nothing
# here writes and nothing here should ever disagree with the bill it came from.


def _sales_report_context(request):
    """Everything both the page and the PDF report, from one set of filters."""
    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))
    month_filter = get_month_filter(request)

    customer_id = request.GET.get("customer_id", "").strip()
    selected_customer = int(customer_id) if customer_id.isdigit() else None

    payment_type = request.GET.get("payment_type", "").strip()
    if payment_type not in {value for value, _ in Bill.PaymentType.choices}:
        payment_type = ""

    # A cancelled bill is not a sale. Leaving them in would overstate every
    # card on the page.
    bills = Bill.objects.select_related("customer").exclude(
        status=Bill.Status.CANCELLED
    )
    if from_date:
        bills = bills.filter(bill_date__gte=from_date)
    if to_date:
        bills = bills.filter(bill_date__lte=to_date)
    if not from_date and not to_date:
        bills = month_filter.apply(bills, field="bill_date")
    if selected_customer:
        bills = bills.filter(customer_id=selected_customer)
    if payment_type:
        bills = bills.filter(payment_type=payment_type)

    bills = bills.annotate(
        # paid_amount can run past total_amount when a payment also clears old
        # debt, and a bill can't owe less than nothing.
        outstanding=Greatest(
            F("total_amount") - F("paid_amount"), Value(ZERO), output_field=MONEY
        )
    ).order_by("bill_date", "id")

    bills = list(bills)
    bill_ids = [bill.pk for bill in bills]

    totals = Bill.objects.filter(pk__in=bill_ids).aggregate(
        sales=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY),
    )
    total_outstanding = sum((bill.outstanding for bill in bills), ZERO)

    # Payments are counted through their bill, so the same date range and the
    # same filters apply to both without asking twice.
    payments = Payment.objects.filter(bill_id__in=bill_ids).select_related(
        "bill", "bill__customer"
    )

    cash_rows = list(
        payments.filter(method=Payment.Method.CASH).order_by("bill__bill_date", "id")
    )
    cheque_rows = list(
        Cheque.objects.filter(payment__bill_id__in=bill_ids)
        .select_related("payment", "payment__bill", "customer")
        .order_by("payment__bill__bill_date", "id")
    )

    total_cash = sum((row.amount for row in cash_rows), ZERO)
    total_cheque = sum((row.amount for row in cheque_rows), ZERO)

    # Cash either stayed in the drawer or was banked; Payment.account says
    # which, and blank means it stayed.
    account_labels = dict(Payment.Account.choices)
    by_account = {"": ZERO}
    for value, _ in Payment.Account.choices:
        by_account[value] = ZERO
    for row in cash_rows:
        by_account[row.account] = by_account.get(row.account, ZERO) + row.amount

    account_totals = [("Physical", by_account.get("", ZERO))]
    for value, label in Payment.Account.choices:
        account_totals.append((f"{label} Acc", by_account.get(value, ZERO)))

    return {
        "bills": bills,
        "cash_rows": cash_rows,
        "cheque_rows": cheque_rows,
        "account_labels": account_labels,
        "account_totals": account_totals,
        "total_sales": totals["sales"],
        "total_cash": total_cash,
        "total_cheque": total_cheque,
        "total_outstanding": total_outstanding,
        "from_date": from_date,
        "to_date": to_date,
        "month_filter": month_filter,
        "selected_customer": selected_customer,
        "payment_type": payment_type,
        "customers": Customer.objects.filter(is_walk_in_account=False),
        "payment_types": Bill.PaymentType.choices,
        "is_filtered": bool(
            from_date or to_date or selected_customer or payment_type
            or not month_filter.is_all_time
        ),
        "generated_at": timezone.localtime(),
    }


@login_required
def sales_report(request):
    context = _sales_report_context(request)
    # The PDF link carries the same filters, so it reports what is on screen.
    context["query"] = request.GET.urlencode()

    # Paged here and not in _sales_report_context, which sales_report_pdf also
    # calls: the totals on this page are struck over every bill in the range,
    # and the PDF is the whole report. Paging the shared builder would cut both
    # down to 50 bills.
    page_obj = _paginate(request, context["bills"], settings.PAGINATE_BY_REPORTS)
    context["page_obj"] = page_obj
    context["bills"] = page_obj.object_list
    return render(request, "core/sales_report.html", context)


def _pdf_response(request, template, context, filename):
    """Render a print template to PDF, or to itself when that isn't possible.

    Shared by every report. The templates are written to stand up unaided —
    WeasyPrint fetches nothing and runs no JavaScript — which is what lets the
    fallback hand the very same document to the browser to print.
    """
    html = render_to_string(template, context, request=request)

    try:
        from weasyprint import HTML
    except (ImportError, OSError):
        # OSError, not just ImportError: `pip install weasyprint` succeeds on
        # Windows and then importing it fails, because the GTK libraries it
        # binds to are not something pip can deliver. Rather than 500, say so
        # and hand back the document.
        messages.warning(
            request,
            "WeasyPrint can't run here, so this is the print view rather than a "
            "PDF download — use your browser's Print to PDF. To get real PDFs, "
            "install WeasyPrint's GTK libraries on the server.",
        )
        return HttpResponse(html)

    pdf = HTML(string=html, base_url=request.build_absolute_uri()).write_pdf()
    response = HttpResponse(pdf, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


@login_required
def sales_report_pdf(request):
    stamp = timezone.localdate().isoformat()
    return _pdf_response(
        request,
        "core/sales_report_pdf.html",
        _sales_report_context(request),
        f"senovka-sales-{stamp}.pdf",
    )


# ------------------------------------------------------------- ledger report


@login_required
def customer_ledger_pdf(request, pk):
    """The per-customer ledger as a document, off the same rows as the page."""
    customer = get_object_or_404(_customers(), pk=pk)

    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))
    rows = _ledger_rows(customer, from_date, to_date)

    context = {
        "customer": customer,
        "rows": rows,
        "from_date": from_date,
        "to_date": to_date,
        "is_filtered": bool(from_date or to_date),
        "total_sale": sum((row["sale"] or ZERO for row in rows), ZERO),
        "total_credit": sum((row["credit"] or ZERO for row in rows), ZERO),
        "closing_balance": rows[-1]["balance"] if rows else ZERO,
        # What the closing balance is *as of*: the end of the range asked for,
        # or today when the range runs to now.
        "as_of": to_date or timezone.localdate(),
        "generated_at": timezone.localtime(),
    }

    # slugify: a customer name is free text, and a raw one in a filename header
    # is at best broken and at worst a way to inject a header.
    stamp = timezone.localdate().isoformat()
    filename = f"ledger_{slugify(customer.name) or customer.pk}_{stamp}.pdf"
    return _pdf_response(request, "core/ledger_pdf.html", context, filename)


def _write_customer_ledger_sheet(ws, customer, from_date=None, to_date=None):
    """Write one customer's ledger onto worksheet `ws`.

    Same six-column shape as the on-screen ledger: date, description, sale,
    credit (money in / discount off), running balance, remaining-on-bill. The
    sheet builder is deliberately its own function so the bulk export drops in
    without duplicating the styling, and a later single-customer Excel button
    can reuse it without any refactor.
    """
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    rows = _ledger_rows(customer, from_date, to_date)

    thin = Side(style="thin")
    border_all = Border(top=thin, bottom=thin, left=thin, right=thin)
    bold = Font(bold=True)
    bold_large = Font(bold=True, size=14)
    center = Alignment(horizontal="center", vertical="center")
    right = Alignment(horizontal="right", vertical="center")
    left = Alignment(horizontal="left", vertical="center", wrap_text=True)

    header_fill = PatternFill("solid", fgColor="1F2937")
    header_font = Font(bold=True, color="FFFFFF")
    fill_note = PatternFill("solid", fgColor="F1F5F9")
    fill_sale = PatternFill("solid", fgColor="FFF1F2")
    fill_credit = PatternFill("solid", fgColor="ECFDF5")

    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 44
    ws.column_dimensions["C"].width = 16
    ws.column_dimensions["D"].width = 16
    ws.column_dimensions["E"].width = 18
    ws.column_dimensions["F"].width = 16

    # Title band.
    ws["A1"] = "Senovka Plastics — Customer Ledger"
    ws["A1"].font = bold_large
    ws.merge_cells("A1:F1")

    ws["A2"] = "Customer:"; ws["B2"] = customer.name; ws["B2"].font = bold
    ws["C2"] = "Phone:"; ws["D2"] = customer.phone or "—"; ws["D2"].font = bold

    period = "All time"
    if from_date and to_date:
        period = f"{from_date:%d %b %Y} → {to_date:%d %b %Y}"
    elif from_date:
        period = f"From {from_date:%d %b %Y}"
    elif to_date:
        period = f"Up to {to_date:%d %b %Y}"
    ws["E2"] = "Period:"; ws["F2"] = period; ws["F2"].font = bold

    for cell_addr in ["A2", "C2", "E2"]:
        ws[cell_addr].font = bold

    # Summary row.
    total_sale = sum((r["sale"] or ZERO for r in rows), ZERO)
    total_credit = sum((r["credit"] or ZERO for r in rows), ZERO)
    closing = rows[-1]["balance"] if rows else ZERO

    ws["A4"] = "Total Billed"; ws["B4"] = float(total_sale)
    ws["C4"] = "Total Received / Credited"; ws["D4"] = float(total_credit)
    ws["E4"] = "Closing Balance"; ws["F4"] = float(closing)
    for addr in ("B4", "D4", "F4"):
        ws[addr].font = bold
        ws[addr].number_format = "#,##0.00"
    for addr in ("A4", "C4", "E4"):
        ws[addr].font = bold

    # Table header.
    headers = ["Date", "Description", "Sale (+)", "Credit (-)", "Balance", "Bill #"]
    header_row = 6
    for idx, name in enumerate(headers, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
        cell.border = border_all

    row_num = header_row + 1
    for r in rows:
        c_date = ws.cell(row=row_num, column=1, value=r["date"].strftime("%d %b %Y"))
        description = r.get("export_description", r["description"])
        if r.get("edit_note"):
            description += f" [{r['edit_note']}]"
        c_desc = ws.cell(row=row_num, column=2, value=description)
        c_sale = ws.cell(
            row=row_num, column=3,
            value=float(r["sale"]) if r["sale"] is not None else "",
        )
        c_credit = ws.cell(
            row=row_num, column=4,
            value=float(r["credit"]) if r["credit"] is not None else "",
        )
        c_bal = ws.cell(row=row_num, column=5, value=float(r["balance"]))
        c_ref = ws.cell(
            row=row_num, column=6,
            value=(f"Bill #{r.get('bill_number') or r['bill_pk']}" if r.get("bill_pk") else ""),
        )

        c_date.alignment = center
        c_desc.alignment = left
        c_sale.alignment = right
        c_credit.alignment = right
        c_bal.alignment = right
        c_ref.alignment = center

        for cell in (c_sale, c_credit, c_bal):
            cell.number_format = "#,##0.00"

        row_fill = None
        if r.get("is_note"):
            row_fill = fill_note
        elif r.get("sale"):
            row_fill = fill_sale
        elif r.get("credit"):
            row_fill = fill_credit

        for c_idx in range(1, 7):
            cell = ws.cell(row=row_num, column=c_idx)
            cell.border = border_all
            if row_fill:
                cell.fill = row_fill
            if r.get("is_note"):
                cell.font = Font(italic=True, color="475569")

        row_num += 1

    if not rows:
        # Empty ledger still gets a "nothing to show" row so the file explains
        # itself when opened rather than looking like a corrupted export.
        cell = ws.cell(
            row=row_num, column=1,
            value="No ledger activity in the selected range.",
        )
        cell.font = Font(italic=True, color="94A3B8")
        ws.merge_cells(start_row=row_num, start_column=1, end_row=row_num, end_column=6)


@login_required
def customer_ledger_bulk_excel(request):
    """Multiple customers' ledgers in one workbook — one sheet each.

    Fired by the "Download ledger (Excel)" button on the customer list. Same
    date-range knobs as the on-screen ledger (`from_date`, `to_date` in the
    query string) so a filtered view can be exported without giving up the
    bounds.
    """
    from openpyxl import Workbook

    ids = _parse_id_list(request)
    if not ids:
        messages.error(request, "Pick at least one customer first.")
        return redirect("core:customer_list")

    from_date = _parse_date(request.GET.get("from_date"))
    to_date = _parse_date(request.GET.get("to_date"))

    customers = list(_customers().filter(pk__in=ids))
    if not customers:
        messages.error(request, "None of the picked customers exist.")
        return redirect("core:customer_list")

    wb = Workbook()
    default_ws = wb.active
    wb.remove(default_ws)

    used_titles = set()
    for customer in customers:
        ws = wb.create_sheet(title=_sheet_title_for(customer.name, used_titles))
        _write_customer_ledger_sheet(ws, customer, from_date, to_date)

    stamp = timezone.localdate().isoformat()
    return _xlsx_response(
        wb, f"customer_ledgers_{len(customers)}customers_{stamp}.xlsx"
    )


# -------------------------------------------------------- outstanding report


def _outstanding_context(request):
    """Every customer's account at a glance, worst debt first."""
    scope = request.GET.get("scope", "owing")
    if scope not in {"owing", "all"}:
        scope = "owing"

    # Subqueries, not Sum() over joins: totalling bills and payments in one
    # query would count each bill once per payment on it. These each aggregate
    # on their own and hand back a single figure.
    live_bills = Bill.objects.filter(customer=OuterRef("pk")).exclude(
        status=Bill.Status.CANCELLED
    )
    billed = (
        live_bills.values("customer").annotate(total=Sum("total_amount")).values("total")
    )
    customer_payments = Payment.objects.filter(
        Q(bill__customer=OuterRef("pk")) | (
            Q(customer=OuterRef("pk"), supplier_bill__isnull=True)
            & (Q(settlement__isnull=False) | Q(customer__is_supplier=False))
        )
    ).exclude(bill__status=Bill.Status.CANCELLED)
    received = (customer_payments.exclude(cheques__status=Cheque.Status.BOUNCED)
        .exclude(settlement__isnull=True, cheques__status=Cheque.Status.HELD)
        .order_by().annotate(account_customer=Coalesce("customer_id", "bill__customer_id"))
        .values("account_customer").annotate(total=Sum("amount")).values("total"))
    last_bill = live_bills.order_by("-bill_date").values("bill_date")[:1]
    last_payment = customer_payments.order_by("-paid_at").values("paid_at")[:1]

    customers = (
        Customer.objects.annotate(
            owed=Case(
                When(balance__lt=0, then=Value(0) - F("balance")),
                default=Value(ZERO),
                output_field=MONEY,
            )
        )
        .annotate(
            available_credit=Greatest(
                F("credit_limit") - F("owed"), Value(ZERO), output_field=MONEY
            ),
            total_billed=Coalesce(Subquery(billed), ZERO, output_field=MONEY),
            total_received=Coalesce(Subquery(received), ZERO, output_field=MONEY),
            last_bill_date=Subquery(last_bill),
            last_payment_at=Subquery(last_payment),
        )
    )

    if scope == "owing":
        customers = customers.filter(balance__lt=0)

    # Worst debt first. Name breaks the ties so the order never wobbles.
    customers = list(customers.order_by("-owed", "name"))

    for customer in customers:
        # The last time anything happened on the account, whichever side it was.
        dates = [
            stamp
            for stamp in (
                customer.last_bill_date,
                timezone.localtime(customer.last_payment_at).date()
                if customer.last_payment_at
                else None,
            )
            if stamp
        ]
        customer.last_transaction = max(dates) if dates else None

    return {
        "customers": customers,
        "scope": scope,
        "total_owed": sum((c.owed for c in customers), ZERO),
        "total_billed": sum((c.total_billed for c in customers), ZERO),
        "total_received": sum((c.total_received for c in customers), ZERO),
        "generated_at": timezone.localtime(),
    }


@login_required
def outstanding_report(request):
    context = _outstanding_context(request)
    context["query"] = request.GET.urlencode()

    # As with the sales report: paged on the page only, never in the builder
    # the PDF shares, and the totals stay struck over every customer in scope.
    page_obj = _paginate(request, context["customers"], settings.PAGINATE_BY_REPORTS)
    context["page_obj"] = page_obj
    context["customers"] = page_obj.object_list
    return render(request, "core/outstanding_report.html", context)


@login_required
def outstanding_report_pdf(request):
    stamp = timezone.localdate().isoformat()
    return _pdf_response(
        request,
        "core/outstanding_pdf.html",
        _outstanding_context(request),
        f"senovka-outstanding-{stamp}.pdf",
    )


# ------------------------------------------------------------- petty cash
# One PettyCashFund per calendar month, auto-created with the previous
# month's closing balance carried forward. Two kinds of movement:
# PettyCashEntry (expense out of the tin) and PettyCashReimbursement (top-up
# into the tin). The list page tabs between them and the fund's
# closing_balance is rewritten on every write via fund.recalculate().


def _petty_cash_context(request, active_tab="expenses"):
    """Everything the petty-cash page needs, whichever tab is showing.

    Called at page load and after every save so a POST error can re-render
    the same page state without a redirect losing the form.
    """
    month_filter = get_month_filter(request)
    # A specific month drives the fund; All time still needs *some* fund to
    # front the page (the "current month" one, so the balance card reads
    # sanely). The list below queries across all funds when in All Time.
    display_month = month_filter.month or timezone.localdate().replace(day=1)
    fund, carried_from = PettyCashFund.for_month(display_month)

    if month_filter.is_all_time:
        expense_qs = PettyCashEntry.objects.filter(
            entry_type=PettyCashEntry.EntryType.EXPENSE
        ).select_related("fund", "added_by").order_by("-date", "-id")
        reimb_qs = PettyCashReimbursement.objects.select_related(
            "fund", "added_by"
        ).order_by("-date", "-id")

        # The summary tiles must describe the whole list below, not the single
        # `fund` used to front the page. Expenses and reimbursements sum across
        # every month; the opening is the earliest month's opening; and the
        # available balance is the *latest* month's closing — the cash actually
        # in the tin now, which the carry-forward chain has rolled up into.
        earliest = PettyCashFund.objects.order_by("month").first()
        latest = PettyCashFund.objects.order_by("-month").first()
        tile_opening = earliest.opening_balance if earliest else Decimal("0.00")
        tile_available = latest.closing_balance if latest else Decimal("0.00")
        tile_expenses = expense_qs.aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0.00")
        tile_reimbursements = reimb_qs.aggregate(
            total=Sum("amount")
        )["total"] or Decimal("0.00")
    else:
        expense_qs = fund.entries.filter(
            entry_type=PettyCashEntry.EntryType.EXPENSE
        ).select_related("added_by").order_by("-date", "-id")
        reimb_qs = fund.reimbursements.select_related("added_by").order_by(
            "-date", "-id"
        )
        tile_opening = fund.opening_balance
        tile_available = fund.available_balance
        tile_expenses = fund.total_expenses
        tile_reimbursements = fund.total_reimbursements

    # Two paginators because the tabs are independent — ?page= applies to
    # whichever tab was clicked, so the two share the same page number and
    # only one tab is ever seen at once.
    expense_page = _paginate(request, expense_qs)
    reimb_page = _paginate(request, reimb_qs)

    return {
        "fund": fund,
        "carried_from": carried_from,
        "month_filter": month_filter,
        "expense_form": PettyCashExpenseForm(),
        "reimbursement_form": PettyCashReimbursementForm(),
        "categories": PettyCashEntry.Category.choices,
        "expense_page": expense_page,
        "expenses": expense_page.object_list,
        "reimbursement_page": reimb_page,
        "reimbursements": reimb_page.object_list,
        "active_tab": active_tab,
        "low_balance_threshold": Decimal("1000.00"),
        # Tile figures: this month's fund normally, but aggregated across every
        # fund when the All-months list is showing, so the tiles match the list.
        "tile_opening": tile_opening,
        "tile_expenses": tile_expenses,
        "tile_reimbursements": tile_reimbursements,
        "tile_available": tile_available,
    }


@login_required
def petty_cash(request):
    """The petty-cash page for one month (or all months when ?month=all).

    The fund for the requested month is auto-created with the previous
    month's closing balance if it does not exist yet — see
    PettyCashFund.for_month. If that happened just now, `carried_from`
    surfaces to the template so a notice can explain the seed balance.
    """
    return render(request, "core/petty_cash.html", _petty_cash_context(request))


def _petty_cash_redirect(request):
    """Where to land after a petty-cash write. Preserves ?month= so a
    correction made against last month does not send the operator back to
    the current month."""
    month = request.GET.get("month") or request.POST.get("month") or ""
    url = reverse("core:petty_cash")
    return redirect(f"{url}?month={month}" if month else url)


@require_POST
@login_required
def petty_cash_expense_create(request):
    form = PettyCashExpenseForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Expense not saved: {form.first_error()}")
        return _petty_cash_redirect(request)

    entry_date = form.cleaned_data["date"]
    with transaction.atomic():
        fund, _ = PettyCashFund.for_month(entry_date)
        entry = form.save(commit=False)
        entry.fund = fund
        entry.added_by = request.user
        entry.entry_type = PettyCashEntry.EntryType.EXPENSE
        entry.save()
        fund.recalculate()

    messages.success(
        request,
        f"Expense of {entry.amount:,.2f} recorded. "
        f"Available: {fund.closing_balance:,.2f}.",
    )
    return _petty_cash_redirect(request)


@require_POST
@login_required
def petty_cash_expense_edit(request, pk):
    entry = get_object_or_404(
        PettyCashEntry.objects.select_related("fund"),
        pk=pk,
        entry_type=PettyCashEntry.EntryType.EXPENSE,
    )
    form = PettyCashExpenseForm(request.POST, instance=entry, require_edit_reason=True)
    if not form.is_valid():
        messages.error(request, f"Edit not saved: {form.first_error()}")
        return _petty_cash_redirect(request)

    new_date = form.cleaned_data["date"]
    with transaction.atomic():
        old_fund = entry.fund
        edited = form.save(commit=False)
        edited.edit_date = timezone.localdate()

        # The date can move an entry between months. Repoint it to the new
        # month's fund and recalculate both funds so neither carries the
        # other's amount by accident.
        if new_date.replace(day=1) != old_fund.month:
            new_fund, _ = PettyCashFund.for_month(new_date)
            edited.fund = new_fund
            edited.save()
            old_fund.recalculate()
            new_fund.recalculate()
        else:
            edited.save()
            old_fund.recalculate()

    messages.success(request, "Expense updated.")
    return _petty_cash_redirect(request)


@require_POST
@login_required
def petty_cash_expense_delete(request, pk):
    entry = get_object_or_404(
        PettyCashEntry.objects.select_related("fund"),
        pk=pk,
        entry_type=PettyCashEntry.EntryType.EXPENSE,
    )
    with transaction.atomic():
        fund = entry.fund
        entry.delete()
        fund.recalculate()

    messages.success(request, "Expense removed.")
    return _petty_cash_redirect(request)


@require_POST
@login_required
def petty_cash_reimbursement_create(request):
    form = PettyCashReimbursementForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Reimbursement not saved: {form.first_error()}")
        return _petty_cash_redirect(request)

    entry_date = form.cleaned_data["date"]
    with transaction.atomic():
        fund, _ = PettyCashFund.for_month(entry_date)
        reimb = form.save(commit=False)
        reimb.fund = fund
        reimb.added_by = request.user
        reimb.save()
        fund.recalculate()

    messages.success(
        request,
        f"Reimbursement of {reimb.amount:,.2f} recorded. "
        f"Available: {fund.closing_balance:,.2f}.",
    )
    return _petty_cash_redirect(request)


@require_POST
@login_required
def petty_cash_reimbursement_edit(request, pk):
    reimb = get_object_or_404(
        PettyCashReimbursement.objects.select_related("fund"), pk=pk
    )
    form = PettyCashReimbursementForm(
        request.POST, instance=reimb, require_edit_reason=True
    )
    if not form.is_valid():
        messages.error(request, f"Edit not saved: {form.first_error()}")
        return _petty_cash_redirect(request)

    new_date = form.cleaned_data["date"]
    with transaction.atomic():
        old_fund = reimb.fund
        edited = form.save(commit=False)
        edited.edit_date = timezone.localdate()

        if new_date.replace(day=1) != old_fund.month:
            new_fund, _ = PettyCashFund.for_month(new_date)
            edited.fund = new_fund
            edited.save()
            old_fund.recalculate()
            new_fund.recalculate()
        else:
            edited.save()
            old_fund.recalculate()

    messages.success(request, "Reimbursement updated.")
    return _petty_cash_redirect(request)


@require_POST
@login_required
def petty_cash_reimbursement_delete(request, pk):
    reimb = get_object_or_404(
        PettyCashReimbursement.objects.select_related("fund"), pk=pk
    )
    with transaction.atomic():
        fund = reimb.fund
        reimb.delete()
        fund.recalculate()

    messages.success(request, "Reimbursement removed.")
    return _petty_cash_redirect(request)


@login_required
def petty_cash_excel(request):
    """Download the current fund's month (or all months) as an .xlsx.

    Honours the same ?month= filter the page uses, so the sheet matches
    exactly what the operator is looking at.
    """
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    context = _petty_cash_context(request)
    fund = context["fund"]
    month_filter = context["month_filter"]

    if month_filter.is_all_time:
        expense_qs = PettyCashEntry.objects.filter(
            entry_type=PettyCashEntry.EntryType.EXPENSE
        ).select_related("fund", "added_by").order_by("-date", "-id")
        reimb_qs = PettyCashReimbursement.objects.select_related(
            "fund", "added_by"
        ).order_by("-date", "-id")
    else:
        expense_qs = fund.entries.filter(
            entry_type=PettyCashEntry.EntryType.EXPENSE
        ).select_related("added_by").order_by("-date", "-id")
        reimb_qs = fund.reimbursements.select_related("added_by").order_by(
            "-date", "-id"
        )

    wb = Workbook()
    ws = wb.active
    ws.title = "Petty Cash"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    section_font = Font(bold=True, size=12)
    right = Alignment(horizontal="right")
    center = Alignment(horizontal="center")

    # Masthead
    ws["A1"] = "Senovka Plastics — Petty Cash"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:F1")

    ws["A2"] = "Period"
    ws["A2"].font = Font(bold=True)
    ws["B2"] = month_filter.label
    ws["D2"] = "Generated"
    ws["D2"].font = Font(bold=True)
    ws["E2"] = timezone.localtime().strftime("%d %b %Y %H:%M")

    # Summary block (only meaningful for a single month)
    row = 4
    if not month_filter.is_all_time:
        ws.cell(row=row, column=1, value="Opening balance").font = Font(bold=True)
        c = ws.cell(row=row, column=2, value=float(fund.opening_balance))
        c.number_format = "#,##0.00"; c.alignment = right
        row += 1
        ws.cell(row=row, column=1, value="Total reimbursements").font = Font(bold=True)
        c = ws.cell(row=row, column=2, value=float(fund.total_reimbursements))
        c.number_format = "#,##0.00"; c.alignment = right
        row += 1
        ws.cell(row=row, column=1, value="Total expenses").font = Font(bold=True)
        c = ws.cell(row=row, column=2, value=float(fund.total_expenses))
        c.number_format = "#,##0.00"; c.alignment = right
        row += 1
        ws.cell(row=row, column=1, value="Closing balance").font = Font(bold=True)
        c = ws.cell(row=row, column=2, value=float(fund.closing_balance))
        c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)
        row += 2

    # Expenses table
    ws.cell(row=row, column=1, value="Expenses").font = section_font
    row += 1
    EXP_HEADERS = ["No", "Date", "Category", "Description", "Receipt No", "Amount"]
    for idx, name in enumerate(EXP_HEADERS, start=1):
        cell = ws.cell(row=row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
    row += 1

    expense_total = Decimal("0.00")
    for i, entry in enumerate(expense_qs, start=1):
        ws.cell(row=row, column=1, value=i).alignment = center
        ws.cell(row=row, column=2, value=entry.date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=3, value=entry.get_category_display())
        ws.cell(row=row, column=4, value=entry.description)
        ws.cell(row=row, column=5, value=entry.receipt_no or "")
        c = ws.cell(row=row, column=6, value=float(entry.amount))
        c.number_format = "#,##0.00"; c.alignment = right
        expense_total += entry.amount
        row += 1

    ws.cell(row=row, column=5, value="Total").font = Font(bold=True)
    ws.cell(row=row, column=5).alignment = right
    c = ws.cell(row=row, column=6, value=float(expense_total))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)
    row += 2

    # Reimbursements table
    ws.cell(row=row, column=1, value="Reimbursements").font = section_font
    row += 1
    REIMB_HEADERS = ["No", "Date", "Given By", "Reason", "", "Amount"]
    for idx, name in enumerate(REIMB_HEADERS, start=1):
        cell = ws.cell(row=row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = center
    row += 1

    reimb_total = Decimal("0.00")
    for i, reimb in enumerate(reimb_qs, start=1):
        ws.cell(row=row, column=1, value=i).alignment = center
        ws.cell(row=row, column=2, value=reimb.date.strftime("%Y-%m-%d"))
        ws.cell(row=row, column=3, value=reimb.given_by)
        ws.cell(row=row, column=4, value=reimb.reason)
        c = ws.cell(row=row, column=6, value=float(reimb.amount))
        c.number_format = "#,##0.00"; c.alignment = right
        reimb_total += reimb.amount
        row += 1

    ws.cell(row=row, column=5, value="Total").font = Font(bold=True)
    ws.cell(row=row, column=5).alignment = right
    c = ws.cell(row=row, column=6, value=float(reimb_total))
    c.number_format = "#,##0.00"; c.alignment = right; c.font = Font(bold=True)

    widths = {"A": 5, "B": 12, "C": 16, "D": 40, "E": 16, "F": 14}
    for letter, width in widths.items():
        ws.column_dimensions[letter].width = width

    if month_filter.is_all_time:
        stamp = "all-months"
    else:
        stamp = fund.month.strftime("%Y-%m")

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="petty_cash_{stamp}.xlsx"'
    )
    return response


@login_required
def petty_cash_pdf(request):
    """Print the current fund's month as a PDF summary + full lists."""
    context = _petty_cash_context(request)
    fund = context["fund"]
    # The PDF is a complete statement of the month — no pagination there,
    # so it needs the full lists rather than a page of them.
    expense_qs = fund.entries.filter(
        entry_type=PettyCashEntry.EntryType.EXPENSE
    ).select_related("added_by").order_by("-date", "-id")
    reimb_qs = fund.reimbursements.select_related("added_by").order_by(
        "-date", "-id"
    )
    context.update({
        "expenses": expense_qs,
        "reimbursements": reimb_qs,
        "generated_at": timezone.localtime(),
    })
    stamp = fund.month.strftime("%Y-%m")
    return _pdf_response(
        request,
        "core/petty_cash_pdf.html",
        context,
        f"senovka-petty-cash-{stamp}.pdf",
    )


# =========================================================== material master
# Suppliers we buy raw material from and the raw materials themselves. Both
# CRUD flows are modal-based on the list page, POST-only edit/delete, and
# super-admin only — a manager can view but not change master data. See
# MaterialSupplier / Material for why these are separate from Customer and
# Product.


@task_permission_required
def material_supplier_list(request):
    suppliers = (
        MaterialSupplier.objects.annotate(
            purchase_count=Count("purchases", distinct=True)
        ).order_by("name")
    )
    page_obj = _paginate(request, suppliers)
    return render(
        request,
        "core/material_supplier_list.html",
        {
            "page_obj": page_obj,
            "suppliers": page_obj.object_list,
            "form": MaterialSupplierForm(),
        },
    )


@require_POST
@task_permission_required
def material_supplier_create(request):
    form = MaterialSupplierForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Supplier not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            supplier = form.save()
        messages.success(request, f"Supplier '{supplier.name}' created.")
    return redirect("core:material_supplier_list")


@require_POST
@task_permission_required
def material_supplier_edit(request, pk):
    supplier = get_object_or_404(MaterialSupplier, pk=pk)
    form = MaterialSupplierForm(request.POST, instance=supplier)
    if not form.is_valid():
        messages.error(request, f"Supplier not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            form.save()
        messages.success(request, "Supplier updated.")
    return redirect("core:material_supplier_list")


@require_POST
@task_permission_required
def material_supplier_delete(request, pk):
    supplier = get_object_or_404(
        MaterialSupplier.objects.annotate(
            purchase_count=Count("purchases", distinct=True)
        ),
        pk=pk,
    )
    if supplier.purchase_count:
        # PROTECT on the FK would raise anyway; say so first.
        messages.error(
            request,
            f"Cannot delete '{supplier.name}' — {supplier.purchase_count} "
            f"purchase{'' if supplier.purchase_count == 1 else 's'} still "
            f"reference it. Deactivate instead.",
        )
        return redirect("core:material_supplier_list")
    try:
        supplier.delete()
        messages.success(request, f"Supplier '{supplier.name}' deleted.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete '{supplier.name}' — other records reference it.",
        )
    return redirect("core:material_supplier_list")


@task_permission_required
def material_list(request):
    materials = (
        Material.objects.annotate(
            purchase_count=Count("purchase_items", distinct=True)
        ).order_by("name")
    )
    page_obj = _paginate(request, materials)
    return render(
        request,
        "core/material_list.html",
        {
            "page_obj": page_obj,
            "materials": page_obj.object_list,
            "form": MaterialForm(),
            "units": Material.Unit.choices,
        },
    )


@require_POST
@task_permission_required
def material_create(request):
    form = MaterialForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Material not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            material = form.save()
        messages.success(request, f"Material '{material.name}' created.")
    return redirect("core:material_list")


@require_POST
@task_permission_required
def material_edit(request, pk):
    material = get_object_or_404(Material, pk=pk)
    form = MaterialForm(request.POST, instance=material)
    if not form.is_valid():
        messages.error(request, f"Material not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            form.save()
        messages.success(request, "Material updated.")
    return redirect("core:material_list")


@require_POST
@task_permission_required
def material_delete(request, pk):
    material = get_object_or_404(
        Material.objects.annotate(
            purchase_count=Count("purchase_items", distinct=True)
        ),
        pk=pk,
    )
    if material.purchase_count:
        messages.error(
            request,
            f"Cannot delete '{material.name}' — {material.purchase_count} "
            f"purchase line{'' if material.purchase_count == 1 else 's'} "
            f"still reference it. Deactivate instead.",
        )
        return redirect("core:material_list")
    try:
        material.delete()
        messages.success(request, f"Material '{material.name}' deleted.")
    except ProtectedError:
        messages.error(
            request,
            f"Cannot delete '{material.name}' — other records reference it.",
        )
    return redirect("core:material_list")


# ======================================================== material purchases
# The main flow. A purchase collects several MaterialPurchaseItems (ordered
# quantities), which are then weighed in over one or more visits to the
# scale — each visit is a MaterialWeighEntry, and MaterialPurchaseItem
# caches the running weighed_qty via recalculate_weighed(). MaterialPurchase
# caches status via refresh_status(). All model helpers.


def _parse_purchase_items(raw_json):
    """Read the items JSON off a purchase POST and return validated dicts.

    Refuses malformed JSON, empty lists, unknown materials, and negative
    numbers. Raises BillError (reused: the message pipeline is the same).
    """
    try:
        rows = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        raise BillError("Item list is malformed.")
    if not isinstance(rows, list) or not rows:
        raise BillError("Add at least one item.")

    material_ids = [
        r.get("material_id") for r in rows if isinstance(r, dict)
    ]
    materials = {
        m.pk: m for m in Material.objects.filter(pk__in=material_ids)
    }

    seen = set()
    items = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise BillError(f"Item {index}: malformed row.")
        material = materials.get(row.get("material_id"))
        if material is None:
            raise BillError(f"Item {index}: material no longer exists.")
        if material.pk in seen:
            raise BillError(f"{material.name} is on this purchase twice.")
        seen.add(material.pk)

        ordered = _decimal(row.get("ordered_qty"), f"Item {index} qty", 3)
        if ordered <= ZERO:
            raise BillError(f"Item {index}: quantity must be above 0.")
        unit_price = _decimal(row.get("unit_price"), f"Item {index} price", 2)
        line_total = (ordered * unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        items.append(
            {
                "material": material,
                "ordered_qty": ordered,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )

    return items


@login_required
def material_purchase_list(request):
    """List of purchases, filtered by status and month."""
    status = request.GET.get("status", "").strip()
    valid_status = {v for v, _ in MaterialPurchase.Status.choices}
    if status not in valid_status:
        status = ""

    month_filter = get_month_filter(request)

    purchases = (
        MaterialPurchase.objects.select_related("supplier", "created_by")
        .annotate(item_count=Count("items", distinct=True))
        .order_by("-purchase_date", "-id")
    )
    if status:
        purchases = purchases.filter(status=status)
    purchases = month_filter.apply(purchases, field="purchase_date")

    page_obj = _paginate(request, purchases)

    return render(
        request,
        "core/material_purchase_list.html",
        {
            "page_obj": page_obj,
            "purchases": page_obj.object_list,
            "status": status,
            "statuses": MaterialPurchase.Status.choices,
            "month_filter": month_filter,
            "is_filtered": bool(status or not month_filter.is_all_time),
        },
    )


def _material_form_context(request, form, items=None, is_edit=False, purchase=None):
    return {
        "form": form,
        "materials": list(
            Material.objects.filter(is_active=True).order_by("name")
        ),
        # For a live "add item" grid on the create page.
        "materials_json": json.dumps([
            {
                "id": m.pk,
                "name": m.name,
                "unit": m.get_unit_display(),
                "unit_price": f"{m.default_unit_price:.2f}",
            }
            for m in Material.objects.filter(is_active=True).order_by("name")
        ]),
        "initial_items_json": json.dumps(items or []),
        "is_edit": is_edit,
        "purchase": purchase,
    }


@login_required
def material_purchase_create(request):
    """GET renders the form, POST saves the purchase and its items."""
    form = MaterialPurchaseHeaderForm(request.POST or None)

    if request.method == "POST":
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(form.first_error())
                items = _parse_purchase_items(request.POST.get("items_json"))

                purchase = form.save(commit=False)
                purchase.created_by = request.user
                purchase.save()
                for item in items:
                    MaterialPurchaseItem.objects.create(
                        purchase=purchase,
                        material=item["material"],
                        ordered_qty=item["ordered_qty"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"],
                    )
                purchase.refresh_status()
        except BillError as exc:
            messages.error(request, f"Purchase not saved: {exc}")
        else:
            messages.success(
                request,
                f"Purchase #{purchase.pk} created ({len(items)} item"
                f"{'' if len(items) == 1 else 's'}, "
                f"{purchase.total_amount:,.2f}).",
            )
            return redirect("core:material_purchase_detail", pk=purchase.pk)

    return render(
        request,
        "core/material_purchase_create.html",
        _material_form_context(request, form),
    )


@login_required
def material_purchase_edit(request, pk):
    purchase = get_object_or_404(MaterialPurchase, pk=pk)

    if request.method == "POST":
        form = MaterialPurchaseHeaderForm(
            request.POST, instance=purchase, require_edit_reason=True
        )
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(form.first_error())
                items = _parse_purchase_items(request.POST.get("items_json"))

                # A rewrite: drop the old items (and their weigh entries via
                # CASCADE) and re-create from the new list. Simpler than
                # trying to diff — a purchase is small and this cannot leave
                # a half-updated set of rows.
                purchase.items.all().delete()
                edited = form.save(commit=False)
                edited.edit_date = timezone.localdate()
                edited.save()
                for item in items:
                    MaterialPurchaseItem.objects.create(
                        purchase=edited,
                        material=item["material"],
                        ordered_qty=item["ordered_qty"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"],
                    )
                edited.refresh_status()
        except BillError as exc:
            messages.error(request, f"Purchase not saved: {exc}")
        else:
            messages.success(request, f"Purchase #{purchase.pk} updated.")
            return redirect("core:material_purchase_detail", pk=purchase.pk)
    else:
        form = MaterialPurchaseHeaderForm(instance=purchase, require_edit_reason=True)

    initial_items = [
        {
            "material_id": item.material_id,
            "material_name": item.material.name,
            "unit": item.material.get_unit_display(),
            "ordered_qty": f"{item.ordered_qty:.3f}",
            "unit_price": f"{item.unit_price:.2f}",
        }
        for item in purchase.items.select_related("material")
    ]

    return render(
        request,
        "core/material_purchase_create.html",
        _material_form_context(
            request, form, items=initial_items, is_edit=True, purchase=purchase
        ),
    )


@require_POST
@task_permission_required
def material_purchase_delete(request, pk):
    purchase = get_object_or_404(MaterialPurchase, pk=pk)
    label = f"Purchase #{purchase.pk} · {purchase.supplier.name}"
    with transaction.atomic():
        # CASCADE takes items and weigh entries with it.
        purchase.delete()
    messages.success(request, f"{label} deleted.")
    return redirect("core:material_purchase_list")


@login_required
def material_purchase_detail(request, pk):
    purchase = get_object_or_404(
        MaterialPurchase.objects.select_related("supplier", "created_by"),
        pk=pk,
    )
    items = (
        purchase.items.select_related("material")
        .prefetch_related("weigh_entries__submitted_by")
    )
    return render(
        request,
        "core/material_purchase_detail.html",
        {
            "purchase": purchase,
            "items": items,
            "weigh_form": MaterialWeighEntryForm(),
        },
    )


def _parse_supplier_order_items(raw_json):
    try:
        rows = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        raise BillError("Item list is malformed.")
    if not isinstance(rows, list) or not rows:
        raise BillError("Add at least one product.")

    product_ids = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or isinstance(row.get("product_id"), bool):
            raise BillError(f"Item {index}: malformed row.")
        try:
            product_id = int(row.get("product_id"))
        except (TypeError, ValueError):
            raise BillError(f"Item {index}: choose a valid product.")
        product_ids.append(product_id)

    products = {
        product.pk: product
        for product in Product.objects.filter(pk__in=product_ids, is_active=True)
    }
    seen = set()
    items = []
    for index, row in enumerate(rows, start=1):
        product = products.get(product_ids[index - 1])
        if product is None:
            raise BillError(f"Item {index}: product no longer available.")
        if product.pk in seen:
            raise BillError(f"{product} is on this order twice.")
        seen.add(product.pk)

        qty = _decimal(row.get("qty"), f"Item {index} qty", 3)
        if qty <= ZERO:
            raise BillError(f"Item {index}: quantity must be above 0.")
        unit = str(row.get("unit") or "").strip()
        if not unit or len(unit) > 30:
            raise BillError(f"Item {index}: enter a valid unit.")
        unit_price = _decimal(row.get("unit_price"), f"Item {index} price", 2)
        line_total = (qty * unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        items.append(
            {
                "product": product,
                "qty": qty,
                "unit": unit,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return items


def _supplier_order_form_context(form, initial_items=None):
    products = list(Product.objects.filter(is_active=True).order_by("name", "size"))
    return {
        "form": form,
        "products_json": [
            {
                "id": product.pk,
                "name": product.name,
                "size": product.size,
                "qty": f"{product.qty:.3f}",
            }
            for product in products
        ],
        "initial_items_json": initial_items or [],
    }


@login_required
def supplier_order_list(request):
    status = request.GET.get("status", "").strip()
    valid_statuses = {value for value, _ in SupplierOrder.Status.choices}
    if status not in valid_statuses:
        status = ""

    orders = (
        SupplierOrder.objects.select_related("supplier", "created_by")
        .annotate(item_count=Count("items", distinct=True))
        .order_by("-order_date", "-id")
    )
    if status:
        orders = orders.filter(status=status)
    page_obj = _paginate(request, orders)
    return render(
        request,
        "core/supplier_order_list.html",
        {
            "page_obj": page_obj,
            "orders": page_obj.object_list,
            "status": status,
            "statuses": SupplierOrder.Status.choices,
        },
    )


@login_required
def supplier_order_create(request):
    form = SupplierOrderHeaderForm(request.POST or None)
    initial_items = []

    if request.method == "POST":
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(
                        next(iter(form.errors.values()))[0]
                        if form.errors
                        else "Check the order details."
                    )
                items = _parse_supplier_order_items(
                    request.POST.get("items_json")
                )
                order = form.save(commit=False)
                order.created_by = request.user
                order.subtotal_amount = sum(
                    (item["line_total"] for item in items), Decimal("0.00")
                )
                order.discount_amount = (
                    order.subtotal_amount * order.discount_percent / Decimal("100")
                ).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                )
                order.total_amount = order.subtotal_amount - order.discount_amount
                order.save()
                SupplierOrderItem.objects.bulk_create(
                    [
                        SupplierOrderItem(
                            order=order,
                            product=item["product"],
                            qty=item["qty"],
                            unit=item["unit"],
                            unit_price=item["unit_price"],
                            line_total=item["line_total"],
                        )
                        for item in items
                    ]
                )
        except BillError as exc:
            messages.error(request, f"Order not saved: {exc}")
            try:
                submitted_items = json.loads(request.POST.get("items_json") or "[]")
                if isinstance(submitted_items, list):
                    initial_items = [
                        row for row in submitted_items if isinstance(row, dict)
                    ]
            except (TypeError, ValueError):
                pass
        else:
            messages.success(request, f"Purchase order #{order.pk} created.")
            return redirect("core:supplier_order_detail", pk=order.pk)
    else:
        raw_product_id = request.GET.get("product_id", "").strip()
        raw_supplier_id = request.GET.get("supplier_id", "").strip()
        try:
            supplier_id = int(raw_supplier_id)
        except ValueError:
            supplier_id = None
        if supplier_id and Customer.objects.filter(
            pk=supplier_id, is_supplier=True, is_active=True
        ).exists():
            form.initial["supplier"] = supplier_id
        try:
            product_id = int(raw_product_id)
        except ValueError:
            product_id = None
        if product_id:
            product = Product.objects.filter(pk=product_id, is_active=True).first()
            if product:
                initial_items = [
                    {
                        "product_id": product.pk,
                        "qty": "1",
                        "unit": "Nos",
                        "unit_price": "0.00",
                    }
                ]

    context = _supplier_order_form_context(form, initial_items)
    context["suppliers_available"] = Customer.objects.filter(
        is_supplier=True, is_active=True
    ).exists()
    return render(request, "core/supplier_order_create.html", context)


@login_required
def supplier_order_edit(request, pk):
    order = get_object_or_404(
        SupplierOrder.objects.select_related("supplier"), pk=pk
    )
    form = SupplierOrderHeaderForm(request.POST or None, instance=order)
    if request.method == "POST":
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(
                        next(iter(form.errors.values()))[0]
                        if form.errors
                        else "Check the order details."
                    )
                items = _parse_supplier_order_items(
                    request.POST.get("items_json")
                )
                edited = form.save(commit=False)
                edited.subtotal_amount = sum(
                    (item["line_total"] for item in items), Decimal("0.00")
                )
                edited.discount_amount = (
                    edited.subtotal_amount
                    * edited.discount_percent
                    / Decimal("100")
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                edited.total_amount = edited.subtotal_amount - edited.discount_amount
                edited.save()
                order.items.all().delete()
                SupplierOrderItem.objects.bulk_create(
                    [
                        SupplierOrderItem(
                            order=order,
                            product=item["product"],
                            qty=item["qty"],
                            unit=item["unit"],
                            unit_price=item["unit_price"],
                            line_total=item["line_total"],
                        )
                        for item in items
                    ]
                )
        except BillError as exc:
            messages.error(request, f"Order not updated: {exc}")
            try:
                submitted_items = json.loads(request.POST.get("items_json") or "[]")
                if isinstance(submitted_items, list):
                    initial_items = [
                        row for row in submitted_items if isinstance(row, dict)
                    ]
                else:
                    initial_items = []
            except (TypeError, ValueError):
                initial_items = []
        else:
            messages.success(request, f"Purchase order #{order.pk} updated.")
            return redirect("core:supplier_order_detail", pk=order.pk)
    else:
        initial_items = [
            {
                "product_id": item.product_id,
                "qty": f"{item.qty:.3f}",
                "unit": item.unit,
                "unit_price": f"{item.unit_price:.2f}",
            }
            for item in order.items.select_related("product")
        ]

    context = _supplier_order_form_context(form, initial_items)
    context["suppliers_available"] = Customer.objects.filter(
        is_supplier=True, is_active=True
    ).exists()
    context["is_edit"] = True
    context["order"] = order
    return render(request, "core/supplier_order_create.html", context)


@login_required
def supplier_order_detail(request, pk):
    order = get_object_or_404(
        SupplierOrder.objects.select_related("supplier", "created_by"), pk=pk
    )
    items = order.items.select_related("product")
    return render(
        request,
        "core/supplier_order_detail.html",
        {"order": order, "items": items},
    )


@require_POST
@task_permission_required
def supplier_order_delete(request, pk):
    order = get_object_or_404(SupplierOrder, pk=pk)
    label = f"Purchase order #{order.pk}"
    with transaction.atomic():
        order.delete()
    messages.success(request, f"{label} deleted.")
    return redirect("core:supplier_order_list")


@require_POST
@task_permission_required
def supplier_order_set_status(request, pk, status):
    order = get_object_or_404(SupplierOrder, pk=pk)
    if status not in {value for value, _ in SupplierOrder.Status.choices}:
        messages.error(request, "Unknown purchase order status.")
        return redirect("core:supplier_order_detail", pk=pk)

    order.status = status
    order.received_at = (
        timezone.localdate() if status == SupplierOrder.Status.RECEIVED else None
    )
    order.save(update_fields=["status", "received_at"])
    messages.success(
        request,
        f"Purchase order #{order.pk} marked as {order.get_status_display()}.",
    )
    return redirect("core:supplier_order_detail", pk=pk)


@login_required
def supplier_order_pdf(request, pk):
    order = get_object_or_404(
        SupplierOrder.objects.select_related("supplier"), pk=pk
    )
    response = _pdf_response(
        request,
        "core/supplier_order_pdf.html",
        {
            "order": order,
            "items": order.items.select_related("product"),
            "subtotal": order.subtotal_amount,
            "discount": order.discount_amount,
            "total": order.total_amount,
        },
        f"purchase-order-{order.pk}.pdf",
    )
    return response


@require_POST
@login_required
def material_purchase_weigh_add(request, item_pk):
    item = get_object_or_404(
        MaterialPurchaseItem.objects.select_related("purchase"), pk=item_pk
    )
    form = MaterialWeighEntryForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Weigh entry not saved: {form.first_error()}")
        return redirect("core:material_purchase_detail", pk=item.purchase_id)

    with transaction.atomic():
        entry = form.save(commit=False)
        entry.purchase_item = item
        entry.submitted_by = request.user
        entry.save()
        item.recalculate_weighed()
        item.purchase.refresh_status()

    messages.success(
        request,
        f"Weighed {entry.weighed_qty} on {entry.weigh_date:%d %b %Y} · "
        f"{item.weighed_qty}/{item.ordered_qty} done.",
    )
    return redirect("core:material_purchase_detail", pk=item.purchase_id)


@require_POST
@login_required
def material_purchase_weigh_edit(request, pk):
    entry = get_object_or_404(
        MaterialWeighEntry.objects.select_related("purchase_item__purchase"),
        pk=pk,
    )
    form = MaterialWeighEntryForm(request.POST, instance=entry)
    if not form.is_valid():
        messages.error(request, f"Weigh entry not saved: {form.first_error()}")
        return redirect(
            "core:material_purchase_detail", pk=entry.purchase_item.purchase_id
        )

    with transaction.atomic():
        edited = form.save()
        edited.purchase_item.recalculate_weighed()
        edited.purchase_item.purchase.refresh_status()

    messages.success(request, "Weigh entry updated.")
    return redirect(
        "core:material_purchase_detail", pk=entry.purchase_item.purchase_id
    )


@require_POST
@login_required
def material_purchase_weigh_delete(request, pk):
    entry = get_object_or_404(
        MaterialWeighEntry.objects.select_related("purchase_item__purchase"),
        pk=pk,
    )
    with transaction.atomic():
        item = entry.purchase_item
        entry.delete()
        item.recalculate_weighed()
        item.purchase.refresh_status()

    messages.success(request, "Weigh entry removed.")
    return redirect("core:material_purchase_detail", pk=item.purchase_id)


# =========================================================== vehicle tracker
# Vehicles, riders, and a log of trips between them. No stock and no money —
# a trip stores start/end odometer readings and a calculated distance, so
# month totals are a sum of legs. See models Vehicle / Rider / VehicleTrip.


def _month_km_for(qs, month_filter, group_field, name_field):
    """A small aggregation: total km and trip count per {vehicle,rider} in
    the given month. Feeds the two summary cards on the trip page."""
    scoped = month_filter.apply(qs, field="trip_date")
    return (
        scoped.values(group_field, name_field)
        .annotate(trips=Count("id"), total_km=Coalesce(Sum("km"), ZERO, output_field=MONEY))
        .order_by("-total_km", name_field)
    )


# ---- Vehicles (super-admin CRUD) ----


@task_permission_required
def vehicle_list(request):
    month_filter = get_month_filter(request)
    trips_this_month = month_filter.apply(
        VehicleTrip.objects.all(), field="trip_date"
    )
    km_by_vehicle = dict(
        trips_this_month.values("vehicle_id")
        .annotate(total=Coalesce(Sum("km"), ZERO, output_field=MONEY))
        .values_list("vehicle_id", "total")
    )
    vehicles = Vehicle.objects.order_by("name")
    for v in vehicles:
        v.km_this_month = km_by_vehicle.get(v.pk, ZERO)
    page_obj = _paginate(request, vehicles)
    return render(
        request,
        "core/vehicle_list.html",
        {
            "page_obj": page_obj,
            "vehicles": page_obj.object_list,
            "form": VehicleForm(),
            "month_filter": month_filter,
        },
    )


@require_POST
@task_permission_required
def vehicle_create(request):
    form = VehicleForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Vehicle not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            vehicle = form.save()
        messages.success(request, f"Vehicle '{vehicle.name}' created.")
    return redirect("core:vehicle_list")


@require_POST
@task_permission_required
def vehicle_edit(request, pk):
    vehicle = get_object_or_404(Vehicle, pk=pk)
    form = VehicleForm(request.POST, instance=vehicle)
    if not form.is_valid():
        messages.error(request, f"Vehicle not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            form.save()
        messages.success(request, "Vehicle updated.")
    return redirect("core:vehicle_list")


@require_POST
@task_permission_required
def vehicle_delete(request, pk):
    vehicle = get_object_or_404(
        Vehicle.objects.annotate(trip_count=Count("trips", distinct=True)), pk=pk
    )
    if vehicle.trip_count:
        messages.error(
            request,
            f"Cannot delete '{vehicle.name}' — {vehicle.trip_count} "
            f"trip{'' if vehicle.trip_count == 1 else 's'} still reference it. "
            f"Deactivate instead.",
        )
        return redirect("core:vehicle_list")
    try:
        vehicle.delete()
        messages.success(request, f"Vehicle '{vehicle.name}' deleted.")
    except ProtectedError:
        messages.error(request, f"Cannot delete '{vehicle.name}' — other records reference it.")
    return redirect("core:vehicle_list")


# ---- Riders (super-admin CRUD) ----


@task_permission_required
def rider_list(request):
    month_filter = get_month_filter(request)
    trips_this_month = month_filter.apply(VehicleTrip.objects.all(), field="trip_date")
    km_by_rider = dict(
        trips_this_month.values("rider_id")
        .annotate(total=Coalesce(Sum("km"), ZERO, output_field=MONEY))
        .values_list("rider_id", "total")
    )
    riders = Rider.objects.order_by("name")
    for r in riders:
        r.km_this_month = km_by_rider.get(r.pk, ZERO)
    page_obj = _paginate(request, riders)
    return render(
        request,
        "core/rider_list.html",
        {
            "page_obj": page_obj,
            "riders": page_obj.object_list,
            "form": RiderForm(),
            "month_filter": month_filter,
        },
    )


@require_POST
@task_permission_required
def rider_create(request):
    form = RiderForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Rider not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            rider = form.save()
        messages.success(request, f"Rider '{rider.name}' created.")
    return redirect("core:rider_list")


@require_POST
@task_permission_required
def rider_edit(request, pk):
    rider = get_object_or_404(Rider, pk=pk)
    form = RiderForm(request.POST, instance=rider)
    if not form.is_valid():
        messages.error(request, f"Rider not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            form.save()
        messages.success(request, "Rider updated.")
    return redirect("core:rider_list")


@require_POST
@task_permission_required
def rider_delete(request, pk):
    rider = get_object_or_404(
        Rider.objects.annotate(trip_count=Count("trips", distinct=True)), pk=pk
    )
    if rider.trip_count:
        messages.error(
            request,
            f"Cannot delete '{rider.name}' — {rider.trip_count} "
            f"trip{'' if rider.trip_count == 1 else 's'} still reference it. "
            f"Deactivate instead.",
        )
        return redirect("core:rider_list")
    try:
        rider.delete()
        messages.success(request, f"Rider '{rider.name}' deleted.")
    except ProtectedError:
        messages.error(request, f"Cannot delete '{rider.name}' — other records reference it.")
    return redirect("core:rider_list")


# ---- Trips ----


def _vehicle_trip_context(request):
    """Everything the trip page needs, whichever the caller. Reused by GET
    and (on failure) the POST fall-back."""
    month_filter = get_month_filter(request)

    vehicle_id = request.GET.get("vehicle", "").strip()
    rider_id = request.GET.get("rider", "").strip()

    trips = (
        VehicleTrip.objects.select_related("vehicle", "rider", "added_by")
        .order_by("-trip_date", "-id")
    )
    trips = month_filter.apply(trips, field="trip_date")
    if vehicle_id.isdigit():
        trips = trips.filter(vehicle_id=int(vehicle_id))
    if rider_id.isdigit():
        trips = trips.filter(rider_id=int(rider_id))

    page_obj = _paginate(request, trips)

    # Summary aggregates over the same month filter.
    scoped = month_filter.apply(VehicleTrip.objects.all(), field="trip_date")
    totals = scoped.aggregate(
        total_km=Coalesce(Sum("km"), ZERO, output_field=MONEY),
        total_trips=Count("id"),
    )

    by_vehicle = _month_km_for(
        VehicleTrip.objects.all(), month_filter, "vehicle_id", "vehicle__name"
    )
    by_rider = _month_km_for(
        VehicleTrip.objects.all(), month_filter, "rider_id", "rider__name"
    )
    most_vehicle = next(iter(by_vehicle), None)
    most_rider = next(iter(by_rider), None)

    return {
        "page_obj": page_obj,
        "trips": page_obj.object_list,
        "form": VehicleTripForm(),
        "month_filter": month_filter,
        "vehicles": Vehicle.objects.filter(is_active=True).order_by("name"),
        "riders": Rider.objects.filter(is_active=True).order_by("name"),
        "selected_vehicle": vehicle_id if vehicle_id.isdigit() else "",
        "selected_rider": rider_id if rider_id.isdigit() else "",
        "is_filtered": bool(vehicle_id or rider_id or not month_filter.is_all_time),
        "total_km": totals["total_km"],
        "total_trips": totals["total_trips"],
        "most_vehicle": most_vehicle,
        "most_rider": most_rider,
        "by_vehicle": by_vehicle,
        "by_rider": by_rider,
    }


@login_required
def vehicle_trip_list(request):
    return render(request, "core/vehicle_trip_list.html", _vehicle_trip_context(request))


def _vehicle_trip_redirect(request):
    """Preserve month + filter args after a write."""
    params = []
    for key in ("month", "vehicle", "rider"):
        value = request.GET.get(key) or request.POST.get(key)
        if value:
            params.append(f"{key}={value}")
    url = reverse("core:vehicle_trip_list")
    return redirect(f"{url}?{'&'.join(params)}" if params else url)


@require_POST
@login_required
def vehicle_trip_create(request):
    form = VehicleTripForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Trip not saved: {form.first_error()}")
        return _vehicle_trip_redirect(request)
    with transaction.atomic():
        trip = form.save(commit=False)
        trip.added_by = request.user
        trip.save()
    messages.success(request, f"Trip logged: {trip.km:g}km on {trip.trip_date:%d %b %Y}.")
    return _vehicle_trip_redirect(request)


@require_POST
@login_required
def vehicle_trip_edit(request, pk):
    trip = get_object_or_404(VehicleTrip, pk=pk)
    form = VehicleTripForm(request.POST, instance=trip)
    if not form.is_valid():
        messages.error(request, f"Trip not saved: {form.first_error()}")
        return _vehicle_trip_redirect(request)
    with transaction.atomic():
        form.save()
    messages.success(request, "Trip updated.")
    return _vehicle_trip_redirect(request)


@require_POST
@login_required
def vehicle_trip_delete(request, pk):
    trip = get_object_or_404(VehicleTrip, pk=pk)
    with transaction.atomic():
        trip.delete()
    messages.success(request, "Trip removed.")
    return _vehicle_trip_redirect(request)


@login_required
def vehicle_trip_pdf(request):
    context = _vehicle_trip_context(request)
    # The PDF is a full monthly report — replace the paged slice with the
    # complete filtered set so nothing is cut off at page 2.
    month_filter = context["month_filter"]
    trips = (
        month_filter.apply(
            VehicleTrip.objects.select_related("vehicle", "rider", "added_by"),
            field="trip_date",
        )
        .order_by("-trip_date", "-id")
    )
    if context["selected_vehicle"]:
        trips = trips.filter(vehicle_id=int(context["selected_vehicle"]))
    if context["selected_rider"]:
        trips = trips.filter(rider_id=int(context["selected_rider"]))
    context["trips"] = list(trips)
    context["generated_at"] = timezone.localtime()
    stamp = (
        month_filter.month.strftime("%Y-%m")
        if not month_filter.is_all_time
        else "all-time"
    )
    return _pdf_response(
        request,
        "core/vehicle_trip_pdf.html",
        context,
        f"senovka-vehicle-trips-{stamp}.pdf",
    )


# ================================================================ order book
# Quotations. Nothing here moves stock, balance or money — see Order for why
# these are their own model rather than a Bill with a status. Reference
# numbers come from ReferenceCounter, which survives deletion; see the model.


def _order_line_price(customer_id, product):
    """The price to quote for `product` when writing an OrderItem for
    `customer_id`. Mirrors the bill-create path: a CustomerPrice override
    wins over Product.default_price; a walk-in (no customer_id) gets the
    default."""
    if customer_id:
        override = CustomerPrice.objects.filter(
            customer_id=customer_id, product=product
        ).values_list("unit_price", flat=True).first()
        if override is not None:
            return override
    return product.default_price


def _parse_order_items(raw_json, customer_id):
    """Read the items JSON off an order POST and return validated dicts.

    Refuses malformed JSON, empty lists, unknown or inactive products,
    duplicated products, and negative numbers. Prices default to the
    customer's own quote if the JSON omitted one — the operator does not
    have to re-type what the AJAX endpoint pre-filled.
    """
    try:
        rows = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        raise BillError("Item list is malformed.")
    if not isinstance(rows, list) or not rows:
        raise BillError("Add at least one item.")

    ids = [r.get("product_id") for r in rows if isinstance(r, dict)]
    products = {p.pk: p for p in Product.objects.filter(pk__in=ids, is_active=True)}

    seen = set()
    items = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise BillError(f"Item {index}: malformed row.")
        product = products.get(row.get("product_id"))
        if product is None:
            raise BillError(f"Item {index}: product no longer available.")
        if product.pk in seen:
            raise BillError(f"{product} is on this order twice.")
        seen.add(product.pk)

        qty = _decimal(row.get("qty"), f"Item {index} qty", 3)
        if qty <= ZERO:
            raise BillError(f"Item {index}: quantity must be above 0.")

        raw_price = row.get("unit_price")
        if raw_price is None or str(raw_price).strip() == "":
            unit_price = _order_line_price(customer_id, product)
        else:
            unit_price = _decimal(raw_price, f"Item {index} price", 2)
        line_total = (qty * unit_price).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        items.append(
            {
                "product": product,
                "qty": qty,
                "unit_price": unit_price,
                "line_total": line_total,
            }
        )
    return items


@login_required
def order_list(request):
    status = request.GET.get("status", "").strip()
    valid_status = {v for v, _ in Order.Status.choices}
    if status not in valid_status:
        status = ""

    month_filter = get_month_filter(request)

    orders = (
        Order.objects.select_related("customer", "created_by")
        .annotate(item_count=Count("items", distinct=True))
        .order_by("-order_date", "-id")
    )
    if status:
        orders = orders.filter(status=status)
    orders = month_filter.apply(orders, field="order_date")

    page_obj = _paginate(request, orders)

    return render(
        request,
        "core/order_list.html",
        {
            "page_obj": page_obj,
            "orders": page_obj.object_list,
            "status": status,
            "statuses": Order.Status.choices,
            "month_filter": month_filter,
            "is_filtered": bool(status or not month_filter.is_all_time),
        },
    )


def _order_form_context(request, form, items=None, is_edit=False, order=None):
    """What both order form pages need. Includes annotated customers so the
    picker shows the running balance alongside each name."""
    return {
        "form": form,
        "customers": _billable_customers(),
        "categories": Category.objects.all(),
        "initial_items_json": json.dumps(items or []),
        "is_edit": is_edit,
        "order": order,
        # The endpoint the JS calls with the picked customer id — reused
        # verbatim from bill creation.
        "products_url_template": reverse(
            "core:bill_products", kwargs={"customer_id": 999999999}
        ),
        "walk_in_customer_id": _walk_in_customer().pk,
        "today": timezone.localdate(),
    }


@login_required
def order_create(request):
    form = OrderHeaderForm(request.POST or None)

    if request.method == "POST":
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(form.first_error())
                cust = form.cleaned_data.get("customer")
                items = _parse_order_items(
                    request.POST.get("items_json"),
                    cust.pk if cust else None,
                )

                order = form.save(commit=False)
                order.created_by = request.user
                order.save()  # save() assigns reference_no from ReferenceCounter.
                for item in items:
                    OrderItem.objects.create(
                        order=order,
                        product=item["product"],
                        qty=item["qty"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"],
                    )
                order.recalculate()
        except BillError as exc:
            messages.error(request, f"Quotation not saved: {exc}")
        else:
            messages.success(
                request,
                f"Quotation {order.reference_no} created ({len(items)} item"
                f"{'' if len(items) == 1 else 's'}, "
                f"{order.total_amount:,.2f}).",
            )
            return redirect("core:order_detail", pk=order.pk)

    return render(
        request,
        "core/order_create.html",
        _order_form_context(request, form),
    )


@login_required
def order_edit(request, pk):
    order = get_object_or_404(Order, pk=pk)

    if request.method == "POST":
        # A confirmed quotation being edited is a serious enough change to
        # want a reason on record — same as edit_reason on bills.
        was_confirmed = order.status == Order.Status.CONFIRMED
        form = OrderHeaderForm(
            request.POST, instance=order, require_edit_reason=was_confirmed
        )
        try:
            with transaction.atomic():
                if not form.is_valid():
                    raise BillError(form.first_error())
                cust = form.cleaned_data.get("customer")
                items = _parse_order_items(
                    request.POST.get("items_json"),
                    cust.pk if cust else None,
                )

                order.items.all().delete()
                edited = form.save(commit=False)
                if was_confirmed:
                    edited.edit_date = timezone.localdate()
                edited.save()
                for item in items:
                    OrderItem.objects.create(
                        order=edited,
                        product=item["product"],
                        qty=item["qty"],
                        unit_price=item["unit_price"],
                        line_total=item["line_total"],
                    )
                edited.recalculate()
        except BillError as exc:
            messages.error(request, f"Quotation not saved: {exc}")
        else:
            messages.success(request, f"Quotation {order.reference_no} updated.")
            return redirect("core:order_detail", pk=order.pk)
    else:
        was_confirmed = order.status == Order.Status.CONFIRMED
        form = OrderHeaderForm(
            instance=order, require_edit_reason=was_confirmed,
            initial={
                "customer_name": order.customer_name,
            },
        )

    initial_items = [
        {
            "product_id": item.product_id,
            "product_name": item.product.name,
            "size": item.product.size,
            "qty": f"{item.qty:.3f}",
            "unit_price": f"{item.unit_price:.2f}",
        }
        for item in order.items.select_related("product")
    ]

    return render(
        request,
        "core/order_create.html",
        _order_form_context(request, form, items=initial_items, is_edit=True, order=order),
    )


@require_POST
@task_permission_required
def order_delete(request, pk):
    order = get_object_or_404(Order, pk=pk)
    ref = order.reference_no
    with transaction.atomic():
        order.delete()  # cascades to OrderItem
    messages.success(request, f"Quotation {ref} deleted.")
    return redirect(_safe_next_url(request, reverse("core:order_list")))


@login_required
def order_detail(request, pk):
    order = get_object_or_404(
        Order.objects.select_related("customer", "created_by"), pk=pk
    )
    items = order.items.select_related("product")
    return render(
        request,
        "core/order_detail.html",
        {
            "order": order,
            "items": items,
        },
    )


@require_POST
@login_required
def order_set_status(request, pk, status):
    order = get_object_or_404(Order, pk=pk)
    back = _safe_next_url(request, reverse("core:order_detail", args=[pk]))
    valid = {v for v, _ in Order.Status.choices}
    if status not in valid:
        messages.error(request, "Unknown status.")
        return redirect(back)
    with transaction.atomic():
        order.status = status
        update_fields = ["status"]
        # Stamp the delivery date once, the first time this order becomes
        # Delivered. Re-running the transition (or moving away and back)
        # must not slide the date forward — the reminder counts from the
        # real delivery day, not from whichever save happens to touch it.
        if status == Order.Status.DELIVERED and order.delivered_at is None:
            order.delivered_at = timezone.localdate()
            update_fields.append("delivered_at")
        order.save(update_fields=update_fields)
    messages.success(
        request,
        f"Quotation {order.reference_no} marked as {order.get_status_display()}.",
    )
    return redirect(back)


def _order_pdf_context(order):
    return {
        "order": order,
        "items": list(order.items.select_related("product")),
        "generated_at": timezone.localtime(),
    }


@login_required
def order_pdf(request, pk):
    order = get_object_or_404(
        Order.objects.select_related("customer"), pk=pk
    )
    return _pdf_response(
        request,
        "core/order_pdf.html",
        _order_pdf_context(order),
        f"quotation_{order.reference_no}.pdf",
    )


@login_required
def order_excel(request, pk):
    """Same content as the PDF, in .xlsx form. openpyxl is a pure-Python
    dependency, so unlike WeasyPrint this always works even on Windows
    without GTK."""
    from io import BytesIO

    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    order = get_object_or_404(
        Order.objects.select_related("customer"), pk=pk
    )
    items = list(order.items.select_related("product"))

    wb = Workbook()
    ws = wb.active
    ws.title = order.reference_no

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    right = Alignment(horizontal="right")

    # Masthead
    ws["A1"] = "Senovka Plastics — Quotation"
    ws["A1"].font = Font(bold=True, size=14)
    ws.merge_cells("A1:F1")

    ws["A2"] = "Ref No"; ws["B2"] = order.reference_no
    ws["C2"] = "Date"; ws["D2"] = order.order_date.strftime("%d %b %Y")
    ws["E2"] = "Status"; ws["F2"] = order.get_status_display()

    ws["A3"] = "Customer"; ws["B3"] = order.display_customer
    if order.valid_until:
        ws["C3"] = "Valid until"
        ws["D3"] = order.valid_until.strftime("%d %b %Y")

    for row in (2, 3):
        for col in ("A", "C", "E"):
            cell = ws[f"{col}{row}"]
            if cell.value:
                cell.font = Font(bold=True)

    # Items header
    HEADERS = ["No", "Product", "Size", "Qty", "Unit Price", "Line Total"]
    header_row = 5
    for idx, name in enumerate(HEADERS, start=1):
        cell = ws.cell(row=header_row, column=idx, value=name)
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center")

    # Items rows
    row_num = header_row + 1
    for i, item in enumerate(items, start=1):
        ws.cell(row=row_num, column=1, value=i)
        ws.cell(row=row_num, column=2, value=item.product.name)
        ws.cell(row=row_num, column=3, value=item.product.size or "—")
        c_qty = ws.cell(row=row_num, column=4, value=float(item.qty))
        c_price = ws.cell(row=row_num, column=5, value=float(item.unit_price))
        c_total = ws.cell(row=row_num, column=6, value=float(item.line_total))
        c_qty.alignment = right
        c_price.alignment = right
        c_total.alignment = right
        c_price.number_format = "#,##0.00"
        c_total.number_format = "#,##0.00"
        c_qty.number_format = "#,##0.000"
        row_num += 1

    # Totals
    row_num += 1

    def totals_row(label, value, bold=False):
        nonlocal row_num
        ws.cell(row=row_num, column=5, value=label).alignment = right
        c = ws.cell(row=row_num, column=6, value=float(value))
        c.alignment = right
        c.number_format = "#,##0.00"
        if bold:
            ws.cell(row=row_num, column=5).font = Font(bold=True)
            c.font = Font(bold=True)
        row_num += 1

    totals_row("Subtotal", order.subtotal)
    if order.delivery_charge:
        totals_row("Delivery", order.delivery_charge)
    if order.discount_amount:
        totals_row("Discount", -order.discount_amount)
    totals_row("Grand total", order.total_amount, bold=True)

    if order.notes:
        row_num += 1
        ws.cell(row=row_num, column=1, value="Notes").font = Font(bold=True)
        ws.cell(row=row_num, column=2, value=order.notes)
        ws.merge_cells(
            start_row=row_num, start_column=2,
            end_row=row_num, end_column=6,
        )

    # Column widths — a rough auto-size based on content length in each column.
    widths = {"A": 5, "B": 32, "C": 12, "D": 10, "E": 14, "F": 14}
    for letter, width in widths.items():
        ws.column_dimensions[letter].width = width

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="quotation_{order.reference_no}.xlsx"'
    )
    return response


@login_required
def order_delivery_note_excel(request, pk):
    """Download the order filled into the supplied delivery-note template."""
    import os
    import re
    from io import BytesIO

    from openpyxl import load_workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.worksheet.properties import PageSetupProperties

    order = get_object_or_404(Order.objects.select_related("customer"), pk=pk)
    items = list(order.items.select_related("product"))
    billing = BillingSettings.load()

    template_path = os.path.join(settings.BASE_DIR, "Book1.xlsx")
    wb = load_workbook(template_path)
    ws = wb.active

    def set_value(cell, value):
        ws[cell] = value if value is not None else ""

    def split_name(product):
        size = (product.size or "").strip()
        name = product.name
        if size and name.upper().startswith(size.upper()):
            name = name[len(size):].strip(" -–")
        name = re.sub(r"\s*-\s*[^-]+$", "", name).strip()
        return size, (name or product.name)

    # Keep the supplied workbook as the source of all formatting, merges,
    # dimensions, labels, payment fields, and signature areas.
    set_value("C1", (billing.company_name or "SENOVKA PLASTICS").upper())
    set_value("F2", re.sub(r"^ORD-", "DN-", order.reference_no or "") or f"DN-{order.pk:04d}")
    set_value("F3", timezone.localdate().strftime("%d/%m/%Y"))
    set_value("F4", order.reference_no or "")
    set_value("C7", order.display_customer)

    raw_address = (order.customer.address or "") if order.customer_id else ""
    address_lines = [line.strip() for line in raw_address.splitlines() if line.strip()]
    set_value("C8", address_lines[0] if address_lines else "")
    set_value("C9", ", ".join(address_lines[1:]) if len(address_lines) > 1 else "")
    set_value("C10", (order.customer.phone or "") if order.customer_id else "")
    set_value("F8", order.order_date.strftime("%d/%m/%Y"))
    set_value("F9", timezone.localdate().strftime("%d/%m/%Y"))

    for row in range(15, 32):
        item_index = row - 15
        if item_index >= len(items):
            for column in ("A", "B", "C", "E", "F", "G"):
                set_value(f"{column}{row}", "")
            continue

        item = items[item_index]
        size, name = split_name(item.product)
        qty = item.qty
        qty_out = int(qty) if qty == qty.to_integral_value() else float(qty)
        set_value(f"A{row}", item_index + 1)
        set_value(f"B{row}", size)
        set_value(f"C{row}", name)
        set_value(f"E{row}", qty_out)
        set_value(f"F{row}", "")
        set_value(f"G{row}", "")

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="delivery_note_{order.reference_no or order.pk}.xlsx"'
    )
    return response

    # ── Palette, straight off the template ───────────────────────────────
    NAVY = "FF1F4E79"        # headings, section bars, table header
    BAND = "FFD9E1F2"        # pale blue label fill
    GREY = "FFF2F2F2"        # grey label fill
    INK = "FF262626"         # label text
    MUTED = "FF404040"       # company address / small print
    FAINT = "FF595959"       # signature captions, disclaimer

    thin = Side(style="thin")
    medium = Side(style="medium")
    dashed = Side(style="dashed")
    box = Border(top=thin, bottom=thin, left=thin, right=thin)

    def F(size, bold=False, italic=False, color=None):
        """Arial at `size`. The template uses Arial throughout; Calibri only
        survives on cells that were never touched."""
        return Font(name="Arial", size=size, bold=bold, italic=italic, color=color)

    def fill(rgb):
        return PatternFill("solid", fgColor=rgb)

    def put(coord, value=None, font=None, align=None, bg=None, border=box,
            numfmt=None):
        cell = ws[coord]
        if value is not None:
            cell.value = value
        if font:
            cell.font = font
        if align:
            cell.alignment = align
        if bg:
            cell.fill = fill(bg)
        if border is not None:
            cell.border = border
        if numfmt:
            cell.number_format = numfmt
        return cell

    L = Alignment(horizontal="left", vertical="center")
    C = Alignment(horizontal="center", vertical="center")
    R = Alignment(horizontal="right", vertical="center")
    CW = Alignment(horizontal="center", vertical="center", wrap_text=True)
    LW = Alignment(horizontal="left", vertical="center", wrap_text=True)
    LT = Alignment(horizontal="left", vertical="top", wrap_text=True)

    QTY_FMT = "#,##0;\\(#,##0\\);\\-"

    # ── Geometry ─────────────────────────────────────────────────────────
    for col, width in (
        ("A", 6.0), ("B", 14.0), ("C", 30.0),
        ("D", 28.5546875), ("E", 23.0), ("F", 39.44140625),
    ):
        ws.column_dimensions[col].width = width

    # The template reserves 17 item rows (15–31). Honour that so a short note
    # prints with the same ruled box the office expects; grow only when an
    # order genuinely has more lines, because truncating an order is worse
    # than a note that runs a little longer.
    ITEM_ROWS = max(17, len(items))
    FIRST_ITEM = 15
    LAST_ITEM = FIRST_ITEM + ITEM_ROWS - 1
    R_TOTAL = LAST_ITEM + 1
    R_REMARK = R_TOTAL + 1
    R_GAP2 = R_REMARK + 1
    R_PAYHEAD = R_GAP2 + 1
    R_PAYROW1 = R_PAYHEAD + 1     # "Payment Method" / CHEQUE NUMBER / CASH / CHEQUE
    R_CASH = R_PAYROW1 + 1        # CASH row
    R_CHQ1 = R_CASH + 1           # first of five CHEQUE NO rows
    R_CHQ_LAST = R_CHQ1 + 4
    R_GAP3 = R_CHQ_LAST + 1
    R_SIGHEAD = R_GAP3 + 1
    R_SIGBOX = R_SIGHEAD + 1
    R_SIGCAP = R_SIGBOX + 1
    R_FOOTER = R_SIGCAP + 1

    heights = {1: 21.75, 2: 21.75, 3: 21.75, 4: 21.75, 5: 6.0, 6: 18.0}
    for r in range(7, 13):
        heights[r] = 18.75
    heights[13] = 6.0
    heights[14] = 30.0
    for r in range(FIRST_ITEM, LAST_ITEM + 1):
        heights[r] = 18.75
    heights[R_TOTAL] = 19.5
    heights[R_REMARK] = 24.0
    heights[R_GAP2] = 6.0
    heights[R_PAYHEAD] = 18.0
    heights[R_PAYROW1] = 18.0
    heights[R_CASH] = 18.0
    for r in range(R_CHQ1, R_CHQ_LAST + 1):
        heights[r] = 18.75
    heights[R_GAP3] = 6.0
    heights[R_SIGHEAD] = 15.75
    heights[R_SIGBOX] = 64.2
    heights[R_SIGCAP] = 13.5
    heights[R_FOOTER] = 24.0
    for row, h in heights.items():
        ws.row_dimensions[row].height = h

    # ── Rows 1–4 · masthead ──────────────────────────────────────────────
    # A1:B4 is the logo well. The dashed inner edges are the template's own
    # "drop the logo here" cue; we drop the real logo in and keep the frame.
    ws.merge_cells("A1:B4")
    put("A1", None, F(9, italic=True, color="FFA6A6A6"), CW, "FFFFFFFF",
        Border(top=thin, bottom=dashed, left=thin, right=dashed))
    put("B1", None, border=Border(top=thin, right=dashed))
    put("A2", None, border=Border(left=thin))
    put("B2", None, border=Border(right=dashed))
    put("A3", None, border=Border(left=thin))
    put("B3", None, border=Border(right=dashed))
    put("A4", None, border=Border(bottom=dashed, left=thin))
    put("B4", None, border=Border(bottom=dashed, right=dashed))

    ws.merge_cells("C1:D2")
    put("C1", billing.company_name.upper(), F(17, bold=True, color=NAVY), L,
        border=Border(top=thin))
    put("D1", None, border=Border(top=thin))

    ws.merge_cells("E1:F1")
    put("E1", "DELIVERY NOTE", F(18, bold=True, color="FFFFFFFF"), C, NAVY,
        Border(top=thin, right=medium))
    put("F1", None, border=Border(top=thin, right=medium))

    # Address / contact strip. Both lines fall back to a blank rather than a
    # placeholder — an unset field should print as nothing, not as "None".
    ws.merge_cells("C3:D3")
    address_line = " ".join((billing.address or "").split())
    put("C3", address_line, F(9, color=MUTED), L, border=None)
    ws.merge_cells("C4:D4")
    contact_bits = []
    if billing.phone:
        contact_bits.append(f"Tel: {billing.phone}")
    if billing.email:
        contact_bits.append(f"Email: {billing.email}")
    put("C4", "  |  ".join(contact_bits), F(9, color=MUTED), L, border=None)

    # Document reference block, right-hand side.
    # The delivery-note number rides on the order's own reference so the two
    # documents can always be matched up by eye: ORD-0008 -> DN-0008.
    dn_no = re.sub(r"^ORD-", "DN-", order.reference_no or "") or f"DN-{order.pk:04d}"
    today = timezone.localdate()
    for row, label, value in (
        (2, "D/N No", dn_no),
        (3, "Date", today.strftime("%d/%m/%Y")),
        (4, "Order No", order.reference_no or ""),
    ):
        put(f"E{row}", label, F(9, bold=True, color=INK), L, BAND)
        put(f"F{row}", value, F(10, bold=True, color=NAVY), L)

    put("A5", None, border=Border(left=thin))
    put("F5", None, border=Border(right=thin))

    # ── Row 6 · section bars ─────────────────────────────────────────────
    ws.merge_cells("A6:C6")
    put("A6", "CUSTOMER DETAILS", F(9, bold=True, color=NAVY), L, BAND)
    put("B6", None, border=Border(top=thin, bottom=thin))
    put("C6", None, border=Border(top=thin, bottom=thin, right=thin))
    ws.merge_cells("D6:F6")
    put("D6", "DELIVERY & TRANSPORT DETAILS", F(9, bold=True, color=NAVY), L,
        BAND, Border(top=thin, bottom=thin, left=thin, right=medium))
    put("E6", None, border=Border(top=thin, bottom=thin))
    put("F6", None, border=Border(top=thin, bottom=thin, right=medium))

    # ── Rows 7–12 · customer (left) and transport (right) ────────────────
    # Address is split across two rows the way the template does it, so a long
    # address wraps into the second line instead of overflowing the column.
    raw_address = (order.customer.address or "") if order.customer_id else ""
    addr_lines = [ln.strip() for ln in raw_address.splitlines() if ln.strip()]
    addr_1 = addr_lines[0] if addr_lines else ""
    addr_2 = ", ".join(addr_lines[1:]) if len(addr_lines) > 1 else ""
    phone = (order.customer.phone or "") if order.customer_id else ""

    ws.merge_cells("A7:B7")
    put("A7", "Customer Name", F(9, bold=True, color=INK), L, GREY)
    put("B7", None, border=Border(top=thin, bottom=thin, right=thin))
    put("C7", order.display_customer, F(10, color="FF000000"), L)

    ws.merge_cells("A8:B9")
    put("A8", "Customer Address", F(9, bold=True, color=INK), L, GREY)
    put("B8", None, border=Border(top=thin, right=thin))
    put("A9", None, border=Border(bottom=thin, left=thin))
    put("B9", None, border=Border(bottom=thin, right=thin))
    put("C8", addr_1, F(10, color="FF000000"), L)
    put("C9", addr_2, F(10, color="FF000000"), L)

    ws.merge_cells("A10:B10")
    put("A10", "Contact No", F(9, bold=True, color=INK), L, GREY)
    put("B10", None, border=Border(top=thin, bottom=thin, right=thin))
    put("C10", phone, F(10, color="FF000000"), L)

    # A11/A12 sit under the customer block with no label — the template keeps
    # them ruled and filled so the left and right columns end level.
    for row in (11, 12):
        put(f"A{row}", None, F(9, bold=True, color=INK),
            Alignment(vertical="center"), GREY,
            Border(top=thin, bottom=thin, left=thin))
        put(f"B{row}", None, F(9, bold=True, color=INK),
            Alignment(vertical="center"), GREY,
            Border(top=thin, bottom=thin, right=thin))
        put(f"C{row}", None, F(10, color="FF000000"), L)

    # Right column. Invoice/vehicle/driver/helper are blank by design — see
    # the docstring.
    transport = (
        ("Invoice No", "", medium),
        ("Order Date", order.order_date.strftime("%d/%m/%Y"), medium),
        ("Delivery Date", today.strftime("%d/%m/%Y"), medium),
        ("Vehicle No", "", medium),
        ("Driver Name", "", thin),
        ("Helper Name", "", thin),
    )
    for offset, (label, value, right_edge) in enumerate(transport):
        row = 7 + offset
        put(f"D{row}", label, F(9, bold=True, color=INK), L, GREY)
        ws.merge_cells(f"E{row}:F{row}")
        put(f"E{row}", value, F(10, color="FF000000"), L,
            border=Border(top=thin, bottom=thin, left=thin, right=right_edge))
        put(f"F{row}", None,
            border=Border(top=thin, bottom=thin, right=right_edge))

    put("A13", None, border=Border(left=thin))
    put("F13", None, border=Border(right=thin))

    # ── Row 14 · item table header ───────────────────────────────────────
    headers = [
        "No", "Size", "Item Name / Description",
        "Ordered Qty", "Issued Qty", "Checked at Customer's Place",
    ]
    for idx, title in enumerate(headers, start=1):
        cell = ws.cell(row=14, column=idx, value=title)
        cell.font = F(9, bold=True, color="FFFFFFFF")
        cell.fill = fill(NAVY)
        cell.alignment = CW
        cell.border = box

    # ── Item rows ────────────────────────────────────────────────────────
    # Product names in this system often lead with their own size ("63mm
    # elbow"), which would print the size twice once it has its own column.
    # Strip the prefix, and the trailing owner tag the catalogue carries.
    def split_name(product):
        size = (product.size or "").strip()
        name = product.name
        if size and name.upper().startswith(size.upper()):
            name = name[len(size):].strip(" -–")
        name = re.sub(r"\s*-\s*[^-]+$", "", name).strip()
        return size, (name or product.name)

    for offset in range(ITEM_ROWS):
        row = FIRST_ITEM + offset
        item = items[offset] if offset < len(items) else None

        if item is not None:
            size, name = split_name(item.product)
            qty = item.qty
            # Quantities are whole units on a delivery note; a fractional
            # count would be a data-entry slip, so render what is stored but
            # drop a meaningless ".000".
            qty_out = int(qty) if qty == qty.to_integral_value() else float(qty)
            ws.cell(row=row, column=1, value=offset + 1)
            ws.cell(row=row, column=2, value=size)
            ws.cell(row=row, column=3, value=name)
            ws.cell(row=row, column=4, value=qty_out)
            # Issued defaults to ordered: the note goes out with the intent to
            # ship the full line, and the store amends by hand when short.
            ws.cell(row=row, column=5, value=qty_out)

        for col in range(1, 7):
            cell = ws.cell(row=row, column=col)
            cell.font = F(10)
            cell.alignment = L if col == 3 else C
            cell.border = box
            if col in (4, 5):
                cell.number_format = QTY_FMT

    # ── Total row ────────────────────────────────────────────────────────
    ws.merge_cells(f"A{R_TOTAL}:C{R_TOTAL}")
    put(f"A{R_TOTAL}", "TOTAL QUANTITY", F(10, bold=True, color=NAVY), R, BAND)
    put(f"B{R_TOTAL}", None, border=Border(top=thin, bottom=thin))
    put(f"C{R_TOTAL}", None, border=Border(top=thin, bottom=thin, right=thin))
    # Live formulas, not baked numbers: the store often crosses out an issued
    # quantity on the printed sheet and re-keys it, and the total should move
    # with it when the file is reopened.
    put(f"D{R_TOTAL}", f"=SUM(D{FIRST_ITEM}:D{LAST_ITEM})",
        F(10, bold=True, color=NAVY), C, BAND, numfmt=QTY_FMT)
    put(f"E{R_TOTAL}", f"=SUM(E{FIRST_ITEM}:E{LAST_ITEM})",
        F(10, bold=True, color=NAVY), C, BAND, numfmt=QTY_FMT)
    put(f"F{R_TOTAL}", None, bg=BAND)

    # ── Remarks ──────────────────────────────────────────────────────────
    ws.merge_cells(f"A{R_REMARK}:B{R_REMARK}")
    put(f"A{R_REMARK}", "Remarks / Special Instructions",
        F(9, bold=True, color=INK), LW, GREY)
    put(f"B{R_REMARK}", None, border=Border(top=thin, bottom=thin, right=thin))
    ws.merge_cells(f"C{R_REMARK}:F{R_REMARK}")
    put(f"C{R_REMARK}", (order.notes or "").strip(), F(10, color="FF000000"),
        LT, border=Border(top=thin, bottom=thin, left=thin, right=medium))
    for col in ("D", "E"):
        put(f"{col}{R_REMARK}", None, border=Border(top=thin, bottom=thin))
    put(f"F{R_REMARK}", None, border=Border(top=thin, bottom=thin, right=medium))

    put(f"A{R_GAP2}", None, border=Border(left=thin))
    put(f"F{R_GAP2}", None, border=Border(right=thin))

    # ── Payment / goods-received bars ────────────────────────────────────
    ws.merge_cells(f"A{R_PAYHEAD}:C{R_PAYHEAD}")
    put(f"A{R_PAYHEAD}", "PAYMENT DETAILS", F(9, bold=True, color=NAVY), L, BAND)
    put(f"B{R_PAYHEAD}", None, border=Border(top=thin, bottom=thin))
    put(f"C{R_PAYHEAD}", None, border=Border(top=thin, bottom=thin, right=thin))
    ws.merge_cells(f"D{R_PAYHEAD}:F{R_PAYHEAD}")
    put(f"D{R_PAYHEAD}", "GOODS RECEIVED CONFIRMATION",
        F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin, right=medium))
    put(f"E{R_PAYHEAD}", None, border=Border(top=thin, bottom=thin))
    put(f"F{R_PAYHEAD}", None, border=Border(top=thin, bottom=thin, right=medium))

    ws.merge_cells(f"A{R_PAYROW1}:B{R_PAYROW1}")
    put(f"A{R_PAYROW1}", "Payment Method", F(9, bold=True, color=INK), L, GREY)
    put(f"B{R_PAYROW1}", None, border=Border(top=thin, bottom=thin, right=thin))
    put(f"C{R_PAYROW1}", "CHEQUE NUMBER", F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin, right=medium))
    put(f"D{R_PAYROW1}", "CASH", F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin, right=medium))
    put(f"E{R_PAYROW1}", "CHEQUE", F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin))
    put(f"F{R_PAYROW1}", None, border=Border(top=thin, left=thin, right=thin))

    ws.merge_cells(f"A{R_CASH}:B{R_CASH}")
    put(f"A{R_CASH}", "CASH", F(9, bold=True, color=INK), C, GREY)
    put(f"B{R_CASH}", None, border=Border(top=thin, bottom=thin, right=thin))
    put(f"C{R_CASH}", None, F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin))
    put(f"D{R_CASH}", None, F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin, right=medium))
    put(f"E{R_CASH}", None, F(9, bold=True, color=NAVY), L, BAND,
        Border(top=thin, bottom=thin, left=thin))
    put(f"F{R_CASH}", None, border=Border(bottom=thin, left=thin, right=thin))

    for row in range(R_CHQ1, R_CHQ_LAST + 1):
        is_first = row == R_CHQ1
        is_last = row == R_CHQ_LAST
        ws.merge_cells(f"A{row}:B{row}")
        # Calibri here, not Arial: the template left these label cells on the
        # workbook default, and matching it keeps the column visually lighter
        # than the Arial labels above it.
        put(f"A{row}", "CHEQUE NO", Font(name="Calibri", size=11),
            Alignment(horizontal="center"))
        put(f"B{row}", None, border=Border(top=thin, bottom=thin, right=thin))
        # The last row's cheque-number cell steps up to 10pt in the template.
        put(f"C{row}", None, F(10 if is_last else 9), L)
        # F on the first row has no top edge — it butts against the CASH row
        # above, which already closed itself with a bottom border.
        f_top = None if is_first else thin
        put(f"D{row}", None, F(8, color=MUTED), LW,
            border=Border(top=thin, bottom=thin, left=thin, right=medium))
        put(f"E{row}", None, F(8, color=MUTED), LW,
            border=Border(top=thin, bottom=thin, left=thin, right=medium))
        put(f"F{row}", None, F(8, color=MUTED), LW,
            border=Border(top=f_top, bottom=thin, left=thin, right=thin))

    put(f"A{R_GAP3}", None, border=Border(left=thin))
    put(f"F{R_GAP3}", None, border=Border(right=thin))

    # ── Signature strip ──────────────────────────────────────────────────
    for start_col, label, right_edge in (
        ("A", "ISSUED BY (Stores)", thin),
        ("C", "DELIVERED BY (Driver)", thin),
        ("E", "RECEIVED BY (Customer)", medium),
    ):
        end_col = chr(ord(start_col) + 1)
        ws.merge_cells(f"{start_col}{R_SIGHEAD}:{end_col}{R_SIGHEAD}")
        put(f"{start_col}{R_SIGHEAD}", label, F(8, bold=True, color=NAVY), C,
            BAND, Border(top=thin, bottom=thin, left=thin, right=right_edge))
        put(f"{end_col}{R_SIGHEAD}", None,
            border=Border(top=thin, bottom=thin, right=right_edge))

        ws.merge_cells(f"{start_col}{R_SIGBOX}:{end_col}{R_SIGBOX}")
        put(f"{start_col}{R_SIGBOX}", None,
            border=Border(top=thin, bottom=thin, left=thin, right=right_edge))
        put(f"{end_col}{R_SIGBOX}", None,
            border=Border(top=thin, bottom=thin, right=right_edge))

    for start_col, caption, edge in (
        ("A", "Name  /  Date", Border(left=thin)),
        ("C", "Name  /  Date", None),
        ("E", "Signature with Rubber Stamp", Border(right=medium)),
    ):
        end_col = chr(ord(start_col) + 1)
        ws.merge_cells(f"{start_col}{R_SIGCAP}:{end_col}{R_SIGCAP}")
        put(f"{start_col}{R_SIGCAP}", caption, F(8, italic=True, color=FAINT), C,
            border=edge)
        put(f"{end_col}{R_SIGCAP}", None,
            border=Border(right=medium) if start_col == "E" else None)

    # ── Disclaimer ───────────────────────────────────────────────────────
    ws.merge_cells(f"A{R_FOOTER}:F{R_FOOTER}")
    put(
        f"A{R_FOOTER}",
        "Goods must be checked at the time of delivery. Claims for shortages "
        "or damages will not be entertained after the customer has signed "
        "this note. This is a delivery note only and is not a receipt for "
        "payment.",
        F(8, color=FAINT), CW,
        border=Border(bottom=thin, left=thin, right=medium),
    )
    for col in ("B", "C", "D", "E"):
        put(f"{col}{R_FOOTER}", None, border=Border(bottom=thin))
    put(f"F{R_FOOTER}", None, border=Border(bottom=thin, right=medium))

    # ── Logo into the well at A1:B4 ──────────────────────────────────────
    # Sized to the merged box (A+B ≈ 145px wide, four 21.75pt rows ≈ 116px)
    # so it sits inside the dashed frame instead of spilling over the company
    # name. A missing or unreadable file must never break the download — the
    # note is still valid without the mark.
    logo_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "static", "images", "logo.jpeg",
    )
    if os.path.exists(logo_path):
        try:
            from openpyxl.drawing.image import Image as XLImage
            from PIL import Image as PILImage

            pil = PILImage.open(logo_path).convert("RGB")
            pil.thumbnail((138, 108), PILImage.LANCZOS)
            buf = BytesIO()
            pil.save(buf, format="PNG")
            buf.seek(0)

            img = XLImage(buf)
            img.width, img.height = pil.size
            img.anchor = "A1"
            ws.add_image(img)
        except Exception:
            pass

    # ── Page setup ───────────────────────────────────────────────────────
    # 67% on A4 portrait is what makes the six columns land inside the
    # printable width; fitToPage without a scale lets Excel pick its own and
    # the note comes out at a different size on every machine.
    ws.sheet_properties.pageSetUpPr = PageSetupProperties(fitToPage=True)
    ws.page_setup.orientation = "portrait"
    ws.page_setup.paperSize = 9  # A4
    ws.page_setup.scale = 67
    ws.page_margins.left = 0.4
    ws.page_margins.right = 0.4
    ws.page_margins.top = 0.4
    ws.page_margins.bottom = 0.4
    ws.page_margins.header = 0.511811023622047
    ws.page_margins.footer = 0.511811023622047
    ws.print_area = f"A1:F{R_FOOTER}"
    ws.sheet_view.showGridLines = False

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = (
        f'attachment; filename="delivery_note_{order.reference_no or order.pk}.xlsx"'
    )
    return response


@login_required
def order_production_check(request):
    """Aggregate ordered quantities per product across active orders and
    compare against current stock. The point is a single view where the
    operator can spot every product that needs production.

    Order status scope:
      sent      — default. Something has actually gone out to the customer.
      confirmed — always included.
      draft     — opt-in via ?scope=all. Drafts are still figures on paper.
      cancelled — never included; a cancelled order isn't owed anything.

    Filters:
      scope=sent|all|shortages   — as above; 'shortages' shows only rows
                                    that need production.
      q=<text>                    — product name filter.
    """
    scope = request.GET.get("scope", "sent").strip()
    if scope not in {"sent", "all", "shortages"}:
        scope = "sent"

    if scope == "all":
        active_statuses = [
            Order.Status.DRAFT, Order.Status.SENT, Order.Status.CONFIRMED,
        ]
    else:
        # 'sent' and 'shortages' both start from the same base — the
        # shortages filter is applied below on the aggregate.
        active_statuses = [Order.Status.SENT, Order.Status.CONFIRMED]

    query = request.GET.get("q", "").strip()

    # One aggregate query: total qty ordered per product across the picked
    # order statuses.
    ordered = (
        OrderItem.objects.filter(order__status__in=active_statuses)
        .values("product_id", "product__name", "product__size", "product__qty")
        .annotate(total_ordered=Coalesce(
            Sum("qty"),
            Decimal("0.000"),
            output_field=DecimalField(max_digits=12, decimal_places=3),
        ))
        .order_by("product__name", "product__size")
    )
    if query:
        ordered = ordered.filter(product__name__icontains=query)

    rows = []
    total_shortage = Decimal("0.000")
    total_ordered_all = Decimal("0.000")
    for row in ordered:
        stock = row["product__qty"] or Decimal("0.000")
        total_ordered = row["total_ordered"] or Decimal("0.000")
        shortage = max(total_ordered - stock, Decimal("0.000"))

        if stock <= 0:
            status = "out_of_stock"
        elif shortage > 0:
            status = "short"
        else:
            status = "sufficient"

        rows.append({
            "product_id": row["product_id"],
            "name": row["product__name"],
            "size": row["product__size"] or "",
            "stock": stock,
            "total_ordered": total_ordered,
            "shortage": shortage,
            "status": status,
        })
        total_ordered_all += total_ordered
        total_shortage += shortage

    if scope == "shortages":
        rows = [r for r in rows if r["shortage"] > 0 or r["status"] == "out_of_stock"]

    # For the per-row detail modal — which orders is this product in? Kept
    # to a small dict rather than fetched per click so the page has no
    # extra round-trips.
    orders_by_product = {}
    if rows:
        involved = OrderItem.objects.filter(
            order__status__in=active_statuses,
            product_id__in=[r["product_id"] for r in rows],
        ).select_related("order").order_by("-order__order_date")
        for oi in involved:
            orders_by_product.setdefault(oi.product_id, []).append({
                "ref": oi.order.reference_no,
                "pk": oi.order_id,
                "qty": oi.qty,
                "customer": oi.order.display_customer,
                "date": oi.order.order_date.strftime("%d %b %Y"),
                "status": oi.order.get_status_display(),
            })

    return render(
        request,
        "core/order_production_check.html",
        {
            "rows": rows,
            "scope": scope,
            "query": query,
            "orders_json": json.dumps(orders_by_product, default=str),
            "totals": {
                "row_count": len(rows),
                "total_ordered": total_ordered_all,
                "total_shortage": total_shortage,
                "shortage_row_count": sum(1 for r in rows if r["shortage"] > 0),
            },
        },
    )


@login_required
@require_POST
def order_production_check_data(request):
    """AJAX endpoint behind the Order Book's live production check.

    Takes the set of order ids the operator has ticked and answers one
    question per product: can the shelf cover everything those orders ask
    for? Nothing outside the selection is considered — an unticked order
    contributes zero. Cancelled and delivered orders are dropped even if
    selected, since a cancelled quotation and an order that has already
    shipped are both not owed any (more) stock.

    Request body: JSON ``{"order_ids": [1, 2, ...]}``. An empty selection is
    a valid request and returns empty result sets so the front-end can show
    its empty state without special-casing.

    Response: two product buckets — ``sufficient`` (shelf covers the whole
    requirement) and ``insufficient`` (production needed) — plus a ``summary``
    block for the dashboard tiles. All quantities are pre-formatted strings
    (3 dp, trailing zeros trimmed) so the client just prints them.
    """
    try:
        payload = json.loads(request.body or "{}")
    except (ValueError, TypeError):
        return JsonResponse({"error": "Malformed request."}, status=400)

    raw_ids = payload.get("order_ids", [])
    if not isinstance(raw_ids, list):
        return JsonResponse({"error": "order_ids must be a list."}, status=400)

    order_ids = []
    for value in raw_ids:
        try:
            order_ids.append(int(value))
        except (ValueError, TypeError):
            continue

    def fmt(quantity):
        """Trim a Decimal to a clean, human string: 12.500 → '12.5', 12 → '12'."""
        q = (quantity or Decimal("0")).quantize(Decimal("0.001"))
        text = format(q, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"

    # Which selected orders actually count (exist and aren't cancelled). We
    # confirm the id set separately from the aggregate so the "selected
    # orders" tile reflects real, countable orders rather than ticked ids.
    valid_ids = list(
        Order.objects.filter(pk__in=order_ids)
        .exclude(status__in=[Order.Status.CANCELLED, Order.Status.DELIVERED])
        .values_list("pk", flat=True)
    )

    sufficient = []
    insufficient = []
    total_shortage = Decimal("0.000")

    if valid_ids:
        ordered = (
            OrderItem.objects.filter(order_id__in=valid_ids)
            .values("product_id", "product__name", "product__size", "product__qty")
            .annotate(required=Coalesce(
                Sum("qty"),
                Decimal("0.000"),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ))
            .order_by("product__name", "product__size")
        )

        for row in ordered:
            available = row["product__qty"] or Decimal("0.000")
            required = row["required"] or Decimal("0.000")
            shortage = required - available

            base = {
                "product_id": row["product_id"],
                "name": row["product__name"],
                "size": row["product__size"] or "",
                "code": f"PRD-{row['product_id']:04d}",
                "required": fmt(required),
                "available": fmt(available),
            }

            if shortage > 0:
                total_shortage += shortage
                insufficient.append({
                    **base,
                    "shortage": fmt(shortage),
                    "production_required": fmt(shortage),
                    # Low-stock flag lets the client paint an amber (rather
                    # than red) indicator when there's some stock but not
                    # enough — matches LOW_STOCK_THRESHOLD used elsewhere.
                    "low_stock": bool(0 < available <= settings.LOW_STOCK_THRESHOLD),
                    "out_of_stock": bool(available <= 0),
                })
            else:
                sufficient.append({
                    **base,
                    "remaining": fmt(available - required),
                    "low_stock": bool(0 < (available - required) <= settings.LOW_STOCK_THRESHOLD),
                })

    total_products = len(sufficient) + len(insufficient)

    return JsonResponse({
        "sufficient": sufficient,
        "insufficient": insufficient,
        "summary": {
            "selected_orders": len(valid_ids),
            "total_products": total_products,
            "ready_count": len(sufficient),
            "production_count": len(insufficient),
            "total_shortage": fmt(total_shortage),
        },
    })


# =========================================================== daily machine run
# The floor log: which machines ran today, who operated them, what they
# were making. Plus a single "other works" row per day for driver,
# material supply, material mixing, and anything else worth noting.


# ---- Machines master (super-admin CRUD) ----


@task_permission_required
def machine_list(request):
    machines = (
        Machine.objects.annotate(run_count=Count("daily_runs", distinct=True))
        .order_by("name")
    )
    page_obj = _paginate(request, machines)
    return render(
        request,
        "core/machine_list.html",
        {
            "page_obj": page_obj,
            "machines": page_obj.object_list,
            "form": MachineForm(),
        },
    )


@require_POST
@task_permission_required
def machine_create(request):
    form = MachineForm(request.POST)
    if not form.is_valid():
        messages.error(request, f"Machine not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            machine = form.save()
        messages.success(request, f"Machine '{machine.name}' added.")
    return redirect("core:machine_list")


@require_POST
@task_permission_required
def machine_edit(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    form = MachineForm(request.POST, instance=machine)
    if not form.is_valid():
        messages.error(request, f"Machine not saved: {form.first_error()}")
    else:
        with transaction.atomic():
            form.save()
        messages.success(request, "Machine updated.")
    return redirect("core:machine_list")


@require_POST
@task_permission_required
def machine_delete(request, pk):
    machine = get_object_or_404(
        Machine.objects.annotate(run_count=Count("daily_runs", distinct=True)),
        pk=pk,
    )
    if machine.run_count:
        messages.error(
            request,
            f"Cannot delete '{machine.name}' — {machine.run_count} "
            f"daily entr{'y' if machine.run_count == 1 else 'ies'} still "
            f"reference it. Deactivate instead.",
        )
        return redirect("core:machine_list")
    try:
        machine.delete()
        messages.success(request, f"Machine '{machine.name}' deleted.")
    except ProtectedError:
        messages.error(request, f"Cannot delete '{machine.name}' — other records reference it.")
    return redirect("core:machine_list")


# ---- The daily run page ----


def _daily_run_date(request):
    """The date this daily-run page is looking at.

    Bookmarked and hand-edited URLs land here too, so garbage should
    default to today rather than 500 — same shape as _parse_date and
    get_month_filter.
    """
    raw = (request.GET.get("date") or request.POST.get("date") or "").strip()
    parsed = _parse_date(raw)
    if parsed is None:
        return timezone.localdate()
    return parsed


@login_required
def daily_run(request):
    """The floor log for one day.

    GET renders the form pre-populated with whatever has been logged for
    the picked date. POST processes every machine row + the other-works
    row in one transaction — if any row fails, none of them save, and the
    page re-renders with the fresh POST values so nothing is lost.
    """
    when = _daily_run_date(request)
    if when > timezone.localdate():
        messages.warning(request, "Future dates land on today.")
        when = timezone.localdate()

    machines = Machine.objects.filter(is_active=True).order_by("name")
    existing = {
        r.machine_id: r
        for r in DailyMachineRun.objects.filter(run_date=when).select_related("machine")
    }
    products = Product.objects.filter(is_active=True).order_by("name", "size")

    other = DailyOtherWork.objects.filter(run_date=when).first()

    if request.method == "POST":
        errors = []
        with transaction.atomic():
            # Machines: one form-set of hidden fields per machine, plus
            # status/operator/product/notes. Machine rows the operator did
            # not touch (all fields blank + status default) are ignored so
            # they do not clutter the audit log.
            for machine in machines:
                prefix = f"m-{machine.pk}"
                status = (request.POST.get(f"{prefix}-status") or "").strip()
                operator = (request.POST.get(f"{prefix}-operator") or "").strip()[:150]
                product_id = (request.POST.get(f"{prefix}-product") or "").strip()
                notes = (request.POST.get(f"{prefix}-notes") or "").strip()[:500]

                if status not in {
                    DailyMachineRun.Status.RUNNING,
                    DailyMachineRun.Status.NOT_WORKING,
                }:
                    # The picker only offers these two, so anything else is
                    # a bookmark from before the choices were fixed. Fall
                    # back to blank rather than 500 so the rest of the
                    # page's data can still save.
                    status = DailyMachineRun.Status.RUNNING

                # Skip rows the operator plainly did not fill in — they
                # would otherwise write a "running with no operator"
                # blank row every time the page is saved.
                already = existing.get(machine.pk)
                if (
                    already is None
                    and status == DailyMachineRun.Status.RUNNING
                    and not operator and not product_id and not notes
                ):
                    continue

                product = None
                if status == DailyMachineRun.Status.RUNNING and product_id.isdigit():
                    product = Product.objects.filter(
                        pk=int(product_id), is_active=True
                    ).first()

                if status == DailyMachineRun.Status.RUNNING and not operator:
                    errors.append(
                        f"{machine.name}: enter an operator or mark the machine as not working."
                    )
                    continue

                run, _ = DailyMachineRun.objects.update_or_create(
                    run_date=when,
                    machine=machine,
                    defaults={
                        "status": status,
                        "operator": operator if status == DailyMachineRun.Status.RUNNING else "",
                        "product": product if status == DailyMachineRun.Status.RUNNING else None,
                        "notes": notes,
                        "logged_by": request.user,
                    },
                )

            # Other works: single row per day. update_or_create is idempotent
            # under the unique(run_date), so re-saving the page is safe.
            other_form = DailyOtherWorkForm(
                request.POST, instance=other or DailyOtherWork(run_date=when)
            )
            if other_form.is_valid():
                other_row = other_form.save(commit=False)
                other_row.run_date = when
                other_row.logged_by = request.user
                if other:
                    other_row.edit_date = timezone.localdate()
                other_row.save()
            else:
                errors.append(f"Other works: {other_form.first_error()}")

            if errors:
                # Roll back everything — a half-saved daily log confuses the
                # accounting more than a re-typing.
                transaction.set_rollback(True)

        if errors:
            for msg in errors:
                messages.error(request, msg)
        else:
            messages.success(
                request,
                f"Daily log for {when:%d %b %Y} saved.",
            )
        return redirect(f"{reverse('core:daily_run')}?date={when.isoformat()}")

    # GET — hand the template a per-machine snapshot of what is on record.
    machine_rows = []
    for machine in machines:
        run = existing.get(machine.pk)
        machine_rows.append({
            "machine": machine,
            "run": run,
            "status": run.status if run else DailyMachineRun.Status.RUNNING,
            "operator": run.operator if run else "",
            "product_id": run.product_id if run and run.product_id else "",
            "notes": run.notes if run else "",
        })

    return render(
        request,
        "core/daily_run.html",
        {
            "when": when,
            "yesterday": when - timedelta(days=1),
            "tomorrow": when + timedelta(days=1),
            "is_today": when == timezone.localdate(),
            "machine_rows": machine_rows,
            "products": products,
            "other": other,
            "other_form": DailyOtherWorkForm(instance=other) if other else DailyOtherWorkForm(),
            "any_active_machines": bool(machines),
        },
    )


@login_required
def daily_run_history(request):
    """Every date that has anything logged — machine runs or other works —
    paginated. Read as a jump list into the per-day page."""
    machine_dates = set(
        DailyMachineRun.objects.values_list("run_date", flat=True).distinct()
    )
    other_dates = set(
        DailyOtherWork.objects.values_list("run_date", flat=True)
    )
    dates = sorted(machine_dates | other_dates, reverse=True)

    # Cheap counts per date — one query each, indexed on run_date.
    from collections import Counter
    machine_counts = Counter(
        DailyMachineRun.objects.filter(status=DailyMachineRun.Status.RUNNING)
        .values_list("run_date", flat=True)
    )
    not_working_counts = Counter(
        DailyMachineRun.objects.filter(status=DailyMachineRun.Status.NOT_WORKING)
        .values_list("run_date", flat=True)
    )
    has_other = {d for d in other_dates}

    rows = [
        {
            "date": d,
            "running": machine_counts.get(d, 0),
            "not_working": not_working_counts.get(d, 0),
            "has_other": d in has_other,
        }
        for d in dates
    ]
    page_obj = _paginate(request, rows)

    return render(
        request,
        "core/daily_run_history.html",
        {
            "page_obj": page_obj,
            "rows": page_obj.object_list,
        },
    )


# ==========================================================================
# Database console — super-admin only, behind a second password
# ==========================================================================
# A raw window on every application table: browse rows, create, edit, delete.
# Two locks stand in front of it, because a slip here corrupts live books:
#   1. @super_admin_required — a manager can't reach it at all.
#   2. A session unlock keyed to a separate access password (settings
#      DB_ADMIN_PASSWORD), so an unattended super-admin session can't wander
#      in without re-authenticating to the console specifically.
# Deletion never blindly cascades: it collects the dependency graph first and,
# when a PROTECTed reference stands in the way, lists exactly what has to go
# first instead of letting the database raise and 500 the page.

from django.apps import apps as _django_apps
from django.contrib.admin.utils import NestedObjects
from django.forms import modelform_factory

DB_ADMIN_SESSION_KEY = "db_console_unlocked"

#: Reused on every generated field so the raw forms look like the rest of the app.
_DB_INPUT_CLASS = (
    "block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 "
    "shadow-sm focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900"
)


def _db_admin_password():
    """The console's own access password. Overridable in settings; falls back
    to the shipped default so a fresh deploy still has a known value to change."""
    return getattr(settings, "DB_ADMIN_PASSWORD", "superaccess123456")


def _db_admin_models():
    """Every model in the `core` app, keyed by its lowercase name.

    Only the application's own tables are exposed. Django's internal plumbing
    (sessions, migrations, content types, permissions) is deliberately left
    out: hand-editing those is how a running site gets bricked, and none of it
    is business data anyone needs to touch here.
    """
    models = _django_apps.get_app_config("core").get_models()
    return {
        m._meta.model_name: m
        for m in sorted(models, key=lambda m: str(m._meta.verbose_name_plural).lower())
    }


def _db_admin_unlocked(request):
    return bool(request.session.get(DB_ADMIN_SESSION_KEY))


def _db_admin_gate(request):
    """Return a redirect response if the console may not be shown, else None.

    Role is already enforced by the decorator; this is the second lock — the
    per-session unlock. Kept as a plain guard call at the top of each view so
    the unlock view itself can opt out of it.
    """
    if not _db_admin_unlocked(request):
        return redirect("core:db_admin_unlock")
    return None


def _style_db_form(form):
    """Give every generated widget the app's input styling, in place."""
    for field in form.fields.values():
        widget = field.widget
        cls = widget.__class__.__name__
        if cls in ("CheckboxInput", "CheckboxSelectMultiple", "RadioSelect", "FileInput", "ClearableFileInput"):
            continue
        existing = widget.attrs.get("class", "")
        widget.attrs["class"] = f"{existing} {_DB_INPUT_CLASS}".strip()
    return form


@super_admin_required
def db_admin_unlock(request):
    """The console's front door: enter the access password to unlock it for
    this session, or lock it back up."""
    if request.method == "POST":
        if request.POST.get("action") == "lock":
            request.session.pop(DB_ADMIN_SESSION_KEY, None)
            messages.success(request, "Database console locked.")
            return redirect("core:profile")

        # Constant-time compare so a wrong password can't be timed out char by char.
        supplied = request.POST.get("password", "")
        if hmac.compare_digest(supplied, _db_admin_password()):
            request.session[DB_ADMIN_SESSION_KEY] = True
            messages.success(request, "Database console unlocked for this session.")
            return redirect("core:db_admin_index")
        messages.error(request, "Wrong access password.")

    return render(
        request,
        "core/db_admin/unlock.html",
        {"unlocked": _db_admin_unlocked(request)},
    )


@super_admin_required
def db_admin_index(request):
    """The table directory: every application table with its row count."""
    gate = _db_admin_gate(request)
    if gate:
        return gate

    tables = []
    for name, model in _db_admin_models().items():
        tables.append({
            "name": name,
            "label": str(model._meta.verbose_name_plural).title(),
            "count": model.objects.count(),
            "field_count": len(model._meta.fields),
        })
    return render(request, "core/db_admin/index.html", {"tables": tables})


@super_admin_required
def db_admin_table(request, model_name):
    """Row-by-row view of one table, newest first, every column shown."""
    gate = _db_admin_gate(request)
    if gate:
        return gate

    model = _db_admin_models().get(model_name)
    if model is None:
        messages.error(request, "No such table.")
        return redirect("core:db_admin_index")

    fields = list(model._meta.fields)
    qs = model.objects.all().order_by("-pk")
    page_obj = _paginate(request, qs, settings.PAGINATE_BY_REPORTS)

    rows = []
    for obj in page_obj.object_list:
        cells = []
        for f in fields:
            # attname gives "customer_id" for an FK, so no extra query per cell.
            value = getattr(obj, f.attname, None)
            text = "" if value is None else str(value)
            if len(text) > 60:
                text = text[:57] + "…"
            cells.append(text)
        rows.append({"pk": obj.pk, "cells": cells, "label": str(obj)})

    return render(request, "core/db_admin/table.html", {
        "model_name": model_name,
        "label": str(model._meta.verbose_name_plural).title(),
        "singular": str(model._meta.verbose_name).title(),
        "columns": [f.attname for f in fields],
        "rows": rows,
        "page_obj": page_obj,
    })


@super_admin_required
def db_admin_row_create(request, model_name):
    gate = _db_admin_gate(request)
    if gate:
        return gate

    model = _db_admin_models().get(model_name)
    if model is None:
        messages.error(request, "No such table.")
        return redirect("core:db_admin_index")

    FormClass = modelform_factory(model, fields="__all__")
    if request.method == "POST":
        form = FormClass(request.POST)
        if form.is_valid():
            try:
                with transaction.atomic():
                    obj = form.save()
                messages.success(request, f"Created {model._meta.verbose_name} #{obj.pk}.")
                return redirect("core:db_admin_table", model_name=model_name)
            except Exception as exc:  # noqa: BLE001 — surface any DB error, never 500
                messages.error(request, f"Create failed: {exc}")
        else:
            messages.error(request, "Fix the highlighted fields.")
    else:
        form = FormClass()

    _style_db_form(form)
    return render(request, "core/db_admin/form.html", {
        "model_name": model_name,
        "singular": str(model._meta.verbose_name).title(),
        "form": form,
        "mode": "create",
    })


@super_admin_required
def db_admin_row_edit(request, model_name, pk):
    gate = _db_admin_gate(request)
    if gate:
        return gate

    model = _db_admin_models().get(model_name)
    if model is None:
        messages.error(request, "No such table.")
        return redirect("core:db_admin_index")

    obj = get_object_or_404(model, pk=pk)
    FormClass = modelform_factory(model, fields="__all__")
    if request.method == "POST":
        form = FormClass(request.POST, instance=obj)
        if form.is_valid():
            try:
                with transaction.atomic():
                    form.save()
                messages.success(request, f"Saved {model._meta.verbose_name} #{pk}.")
                return redirect("core:db_admin_table", model_name=model_name)
            except Exception as exc:  # noqa: BLE001
                messages.error(request, f"Save failed: {exc}")
        else:
            messages.error(request, "Fix the highlighted fields.")
    else:
        form = FormClass(instance=obj)

    _style_db_form(form)
    return render(request, "core/db_admin/form.html", {
        "model_name": model_name,
        "singular": str(model._meta.verbose_name).title(),
        "obj_label": str(obj),
        "pk": pk,
        "form": form,
        "mode": "edit",
    })


@super_admin_required
def db_admin_row_delete(request, model_name, pk):
    """Delete a row — but only after showing exactly what it drags with it.

    NestedObjects walks the dependency graph. Anything held by a PROTECTed
    foreign key lands in `collector.protected`: those rows block the delete,
    and the page lists them (with a link each) so the operator can clear them
    one at a time rather than the database raising a ProtectedError mid-request.
    Everything in the CASCADE tree is shown too, so the blast radius is visible
    before the button is pressed.
    """
    gate = _db_admin_gate(request)
    if gate:
        return gate

    model = _db_admin_models().get(model_name)
    if model is None:
        messages.error(request, "No such table.")
        return redirect("core:db_admin_index")

    obj = get_object_or_404(model, pk=pk)
    exposed = _db_admin_models()

    collector = NestedObjects(using="default")
    collector.collect([obj])

    protected = []
    for p in collector.protected:
        meta = p._meta
        protected.append({
            "label": str(p),
            "model_label": str(meta.verbose_name).title(),
            "model_name": meta.model_name,
            "pk": p.pk,
            "linkable": meta.model_name in exposed,
        })

    # Flatten the nested cascade list into "what will be deleted", self first.
    cascade = []

    def _walk(items):
        for item in items:
            if isinstance(item, list):
                _walk(item)
            else:
                meta = item._meta
                cascade.append({
                    "label": str(item),
                    "model_label": str(meta.verbose_name).title(),
                    "is_self": item.__class__ is model and item.pk == obj.pk,
                })

    _walk(collector.nested())

    if request.method == "POST" and not protected:
        try:
            with transaction.atomic():
                obj.delete()
            extra = max(len(cascade) - 1, 0)
            note = f" and {extra} related row(s)" if extra else ""
            messages.success(request, f"Deleted {model._meta.verbose_name} #{pk}{note}.")
            return redirect("core:db_admin_table", model_name=model_name)
        except ProtectedError:
            messages.error(request, "Blocked by protected references — clear the listed rows first.")
        except Exception as exc:  # noqa: BLE001
            messages.error(request, f"Delete failed: {exc}")

    return render(request, "core/db_admin/delete.html", {
        "model_name": model_name,
        "singular": str(model._meta.verbose_name).title(),
        "obj_label": str(obj),
        "pk": pk,
        "protected": protected,
        "cascade": cascade,
        "blocked": bool(protected),
    })


# ------------------------------------------------------------ customer returns
# Goods sent back by a customer. Saving one credits the customer's balance and
# puts every non-damaged line back on the shelf — see CustomerReturn for why it
# is its own model rather than a negative bill.


def _return_line_restocks(reason):
    """Whether a returned line goes back into stock. Damaged goods do not."""
    return reason != CustomerReturnItem.Reason.DAMAGED


def _bill_label(bill):
    """A bill as the bill list shows it: its bill_number, not its pk."""
    return f"#{bill.bill_number:04d}" if bill.bill_number else f"#{bill.pk:04d}"


def _return_bills_for(customer):
    """The bills a return may be tied to: the customer's own, not cancelled."""
    return (
        Bill.objects.filter(customer=customer)
        .exclude(status__in=[Bill.Status.CANCELLED, Bill.Status.DRAFT])
        .order_by("-bill_date", "-id")
    )


def _parse_return_items(raw_json, customer):
    """Read the items JSON off a return POST and return validated dicts.

    Unlike a bill or quotation, one product may appear on several lines: part
    of a delivery can come back damaged and the rest in good order, and those
    two lines move stock differently. A blank price falls back to the price
    this customer is charged for the product.
    """
    try:
        rows = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        raise BillError("Item list is malformed.")
    if not isinstance(rows, list) or not rows:
        raise BillError("Add at least one returned item.")

    ids = [r.get("product_id") for r in rows if isinstance(r, dict)]
    products = {p.pk: p for p in Product.objects.filter(pk__in=ids)}
    reasons = {value for value, _ in CustomerReturnItem.Reason.choices}

    items = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise BillError(f"Item {index}: malformed row.")
        product = products.get(row.get("product_id"))
        if product is None:
            raise BillError(f"Item {index}: product no longer exists.")

        qty = _decimal(row.get("qty"), f"{product} quantity", 3)
        if qty <= ZERO:
            raise BillError(f"{product}: return quantity must be above 0.")

        raw_price = row.get("unit_price")
        if raw_price is None or str(raw_price).strip() == "":
            unit_price = _order_line_price(customer.pk, product)
        else:
            unit_price = _decimal(raw_price, f"{product} price", 2)

        reason = str(row.get("reason") or "").strip()
        if reason not in reasons:
            raise BillError(f"{product}: choose a reason for the return.")
        reason_note = str(row.get("reason_note") or "").strip()[:255]
        if reason == CustomerReturnItem.Reason.OTHER and not reason_note:
            raise BillError(f"{product}: describe the reason when choosing Other.")

        items.append(
            {
                "product": product,
                "qty": qty,
                "unit_price": unit_price,
                "line_total": (qty * unit_price).quantize(
                    Decimal("0.01"), rounding=ROUND_HALF_UP
                ),
                "reason": reason,
                "reason_note": reason_note,
                "restocked": _return_line_restocks(reason),
            }
        )
    return items


def _return_items_json(items):
    """Items as the form's JS expects them, for re-drawing a refused form."""
    return [
        {
            "product_id": item["product"].pk,
            "product_name": item["product"].name,
            "size": item["product"].size,
            "qty": f"{item['qty']:.3f}",
            "unit_price": f"{item['unit_price']:.2f}",
            "reason": item["reason"],
            "reason_note": item["reason_note"],
        }
        for item in items
    ]


def _posted_return_items(raw_json):
    """Best-effort read of a refused form's lines, so the operator does not
    have to key them in again. Anything unreadable is simply dropped."""
    try:
        rows = json.loads(raw_json or "[]")
    except (ValueError, TypeError):
        return []
    if not isinstance(rows, list):
        return []
    rows = [r for r in rows if isinstance(r, dict)]
    products = {
        p.pk: p
        for p in Product.objects.filter(pk__in=[r.get("product_id") for r in rows])
    }
    kept = []
    for row in rows:
        product = products.get(row.get("product_id"))
        if product is None:
            continue
        kept.append(
            {
                "product_id": product.pk,
                "product_name": product.name,
                "size": product.size,
                "qty": str(row.get("qty") or ""),
                "unit_price": str(row.get("unit_price") or ""),
                "reason": str(row.get("reason") or ""),
                "reason_note": str(row.get("reason_note") or ""),
            }
        )
    return kept


def _restock_after(products, write):
    """Run `write` (which adds or removes restocked return lines) and re-flow
    the stock of every product it touches.

    Goes through the same opening/recompute walk as a stock adjustment rather
    than bumping Product.qty directly, so a return dated before a later shelf
    count is absorbed by that count instead of being added on top of it. With
    no adjustments on the product the walk is plain addition.
    """
    openings = {}
    for product in products:
        locked = Product.objects.select_for_update().get(pk=product.pk)
        openings[product.pk] = (locked, _stock_opening(locked))
    write()
    for locked, opening in openings.values():
        _recompute_stock(locked, opening)


@login_required
def customer_return_list(request):
    month_filter = get_month_filter(request)
    query = request.GET.get("q", "").strip()
    customer_id = request.GET.get("customer", "").strip()

    returns = (
        CustomerReturn.objects.select_related("customer", "bill", "created_by")
        .annotate(
            item_count=Count("items", distinct=True),
            restocked_qty=Coalesce(
                Sum("items__qty", filter=Q(items__restocked=True)),
                Value(Decimal("0.000")),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ),
            damaged_qty=Coalesce(
                Sum("items__qty", filter=Q(items__restocked=False)),
                Value(Decimal("0.000")),
                output_field=DecimalField(max_digits=12, decimal_places=3),
            ),
        )
        .order_by("-return_date", "-id")
    )
    returns = month_filter.apply(returns, field="return_date")
    if customer_id.isdigit():
        returns = returns.filter(customer_id=int(customer_id))
    if query:
        returns = returns.filter(
            Q(reference_no__icontains=query) | Q(customer__name__icontains=query)
        )

    totals = CustomerReturn.objects.filter(pk__in=returns.values("pk")).aggregate(
        count=Count("pk"),
        value=Coalesce(Sum("total_amount"), ZERO, output_field=MONEY),
    )
    page_obj = _paginate(request, returns)

    return render(
        request,
        "core/customer_return_list.html",
        {
            "page_obj": page_obj,
            "returns": page_obj.object_list,
            "month_filter": month_filter,
            "query": query,
            "customer_id": customer_id,
            "customers": Customer.objects.filter(returns__isnull=False)
            .distinct()
            .order_by("name"),
            "total_count": totals["count"],
            "total_value": totals["value"],
            "is_filtered": bool(query or customer_id or not month_filter.is_all_time),
        },
    )


@login_required
def customer_return_create(request):
    today = timezone.localdate()
    form_values = {
        "customer": "",
        "bill": "",
        "return_date": today.isoformat(),
        "notes": "",
    }
    initial_items = []

    if request.method == "POST":
        form_values = {
            key: (request.POST.get(key) or "").strip() for key in form_values
        }
        try:
            with transaction.atomic():
                customer_id = form_values["customer"]
                customer = (
                    Customer.objects.select_for_update()
                    .filter(pk=int(customer_id), is_walk_in_account=False)
                    .first()
                    if customer_id.isdigit()
                    else None
                )
                if customer is None:
                    raise BillError("Choose the customer returning the goods.")

                bill = None
                if form_values["bill"]:
                    bill = (
                        _return_bills_for(customer)
                        .filter(pk=int(form_values["bill"]))
                        .first()
                        if form_values["bill"].isdigit()
                        else None
                    )
                    if bill is None:
                        raise BillError("That bill is not one of this customer's bills.")

                return_date = _parse_date(form_values["return_date"])
                if return_date is None:
                    raise BillError("Enter the return date.")
                if return_date > today:
                    raise BillError("A return can't be dated in the future.")

                items = _parse_return_items(request.POST.get("items_json"), customer)
                total = sum((item["line_total"] for item in items), ZERO)

                customer_return = CustomerReturn.objects.create(
                    customer=customer,
                    bill=bill,
                    return_date=return_date,
                    notes=form_values["notes"],
                    total_amount=total,
                    balance_before=customer.balance,
                    balance_after=customer.balance + total,
                    created_by=request.user,
                )

                restock_products = {
                    item["product"].pk: item["product"]
                    for item in items
                    if item["restocked"]
                }
                shelf = {
                    p.pk: p.qty
                    for p in Product.objects.filter(pk__in=[i["product"].pk for i in items])
                }

                def write_items():
                    for item in items:
                        before = shelf[item["product"].pk]
                        after = before + item["qty"] if item["restocked"] else before
                        shelf[item["product"].pk] = after
                        CustomerReturnItem.objects.create(
                            customer_return=customer_return,
                            product=item["product"],
                            qty=item["qty"],
                            unit_price=item["unit_price"],
                            line_total=item["line_total"],
                            reason=item["reason"],
                            reason_note=item["reason_note"],
                            restocked=item["restocked"],
                            stock_before=before,
                            stock_after=after,
                        )

                _restock_after(restock_products.values(), write_items)
                Customer.objects.filter(pk=customer.pk).update(
                    balance=F("balance") + total
                )
        except BillError as exc:
            messages.error(request, f"Return not saved: {exc}")
            initial_items = _posted_return_items(request.POST.get("items_json"))
        else:
            messages.success(
                request,
                f"Return {customer_return.reference_no} saved — {total:,.2f} credited "
                f"to {customer.name} (balance {customer_return.balance_before:,.2f} → "
                f"{customer_return.balance_after:,.2f}).",
            )
            return redirect("core:customer_return_detail", pk=customer_return.pk)

    return render(
        request,
        "core/customer_return_create.html",
        {
            "customers": _billable_customers(),
            "categories": Category.objects.all(),
            "form_values": form_values,
            "initial_items_json": json.dumps(initial_items),
            "reasons": CustomerReturnItem.Reason.choices,
            "damaged_reason": CustomerReturnItem.Reason.DAMAGED,
            "other_reason": CustomerReturnItem.Reason.OTHER,
            "products_url_template": reverse(
                "core:bill_products", kwargs={"customer_id": 999999999}
            ),
            "bills_url_template": reverse(
                "core:customer_return_bills", kwargs={"customer_id": 999999999}
            ),
            "today": today,
        },
    )


@require_GET
@login_required
def customer_return_bills(request, customer_id):
    """The picked customer's bills, for the optional bill dropdown."""
    customer = Customer.objects.filter(pk=customer_id).first()
    if customer is None:
        return JsonResponse({"error": "That customer no longer exists."}, status=404)
    bills = [
        {
            "id": bill.pk,
            "label": (
                f"{_bill_label(bill)} · {bill.bill_date:%d %b %Y} · "
                f"{bill.total_amount:,.2f}"
            ),
        }
        for bill in _return_bills_for(customer)[:200]
    ]
    return JsonResponse({"bills": bills})


@login_required
def customer_return_detail(request, pk):
    customer_return = get_object_or_404(
        CustomerReturn.objects.select_related("customer", "bill", "created_by"),
        pk=pk,
    )
    items = list(customer_return.items.select_related("product"))
    restocked = [item for item in items if item.restocked]
    return render(
        request,
        "core/customer_return_detail.html",
        {
            "ret": customer_return,
            "items": items,
            "bill_label": _bill_label(customer_return.bill) if customer_return.bill else "",
            "restocked_qty": sum((i.qty for i in restocked), Decimal("0.000")),
            "damaged_qty": sum(
                (i.qty for i in items if not i.restocked), Decimal("0.000")
            ),
            "restocked_value": sum((i.line_total for i in restocked), ZERO),
        },
    )


@require_POST
@task_permission_required
def customer_return_delete(request, pk):
    """Undo a return: take its credit back off the customer and its restocked
    lines back off the shelf, then remove it."""
    customer_return = get_object_or_404(CustomerReturn, pk=pk)
    ref = customer_return.reference_no
    with transaction.atomic():
        customer_return = CustomerReturn.objects.select_for_update().get(pk=pk)
        restocked = {
            item.product_id: item.product
            for item in customer_return.items.select_related("product")
            if item.restocked
        }
        Customer.objects.filter(pk=customer_return.customer_id).update(
            balance=F("balance") - customer_return.total_amount
        )
        _restock_after(restocked.values(), customer_return.delete)

    messages.success(
        request,
        f"Return {ref} deleted — its credit and restocked items have been reversed.",
    )
    return redirect("core:customer_return_list")
