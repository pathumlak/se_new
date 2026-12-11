import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django import forms
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date

from .models import (
    BillingSettings,
    CashDrawer,
    Category,
    Cheque,
    Customer,
    CustomerBalanceAdjustment,
    DailyOtherWork,
    Machine,
    Material,
    MaterialPurchase,
    MaterialSupplier,
    MaterialWeighEntry,
    Order,
    Payment,
    PettyCashEntry,
    PettyCashReimbursement,
    Product,
    ProductionEntry,
    Rider,
    StockAdjustment,
    SupplierOrder,
    User,
    Vehicle,
    VehicleTrip,
)

INPUT_CLASSES = (
    "block w-full rounded-lg border border-slate-300 px-3 py-2 text-sm text-slate-900 "
    "placeholder:text-slate-400 shadow-sm "
    "focus:border-slate-900 focus:outline-none focus:ring-1 focus:ring-slate-900"
)

SELECT_CLASSES = INPUT_CLASSES + " bg-white"

CHECKBOX_CLASSES = (
    "h-4 w-4 rounded border-slate-300 text-slate-900 "
    "focus:ring-1 focus:ring-slate-900"
)


class UserCreateForm(forms.ModelForm):
    """Create a staff account.

    No password field: there is no self-registration, so the first password is
    generated and shown to the super admin once, rather than chosen by whoever
    happens to be filling the form in.
    """

    class Meta:
        model = User
        fields = ["username", "first_name", "last_name", "email", "role", "is_active"]
        labels = {
            "first_name": "First name",
            "last_name": "Last name",
            "is_active": "Active",
        }
        widgets = {
            "username": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. nimal",
                    "autofocus": True,
                    "autocapitalize": "none",
                }
            ),
            "first_name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Nimal"}
            ),
            "last_name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Perera"}
            ),
            "email": forms.EmailInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. nimal@senovka.lk"}
            ),
            "role": forms.Select(attrs={"class": SELECT_CLASSES}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }
        help_texts = {
            "username": "Used to sign in. It cannot be changed later.",
            "email": "Leave blank if you don't have one.",
            "is_active": "An inactive account cannot sign in.",
        }

    def clean_username(self):
        """Stored lower-cased. Django's username lookup is case-sensitive, so
        'Nimal' and 'nimal' would otherwise be two accounts that look like one.
        """
        username = self.cleaned_data["username"].strip().lower()
        if User.objects.filter(username__iexact=username).exists():
            raise forms.ValidationError("That username is taken.")
        return username


class UserEditForm(forms.ModelForm):
    """Edit a staff account.

    `username` is absent: it identifies the account, and every record already
    written points at this row — renaming it would rewrite history.

    `role` and `is_active` are *removed from the form* when a super admin edits
    their own account, not just disabled in the template. A disabled input is
    still a field the POST can carry, so hiding alone would let a super admin
    demote or lock themselves out by hand. Dropping them means their POST
    cannot reach those columns at all.
    """

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email", "role", "is_active"]
        labels = {
            "first_name": "First name",
            "last_name": "Last name",
            "is_active": "Active",
        }
        widgets = {
            "first_name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "autofocus": True}
            ),
            "last_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "email": forms.EmailInput(attrs={"class": INPUT_CLASSES}),
            "role": forms.Select(attrs={"class": SELECT_CLASSES}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }
        help_texts = {
            "email": "Leave blank if you don't have one.",
            "is_active": "An inactive account cannot sign in. Records they "
            "already created are not affected.",
        }

    def __init__(self, *args, is_self=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.is_self = is_self
        if is_self:
            del self.fields["role"]
            del self.fields["is_active"]


class CategoryForm(forms.ModelForm):
    class Meta:
        model = Category
        fields = ["name", "description"]
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. PVC Fittings",
                    "autofocus": True,
                }
            ),
            "description": forms.Textarea(
                attrs={
                    "class": INPUT_CLASSES,
                    "rows": 4,
                    "placeholder": "What belongs in this category?",
                }
            ),
        }

    def clean_name(self):
        """Collapse surrounding whitespace so ' PVC ' can't slip past the
        unique constraint as a near-duplicate of 'PVC'."""
        return self.cleaned_data["name"].strip()


class ProductForm(forms.ModelForm):
    """Create/edit a product.

    `qty` is deliberately absent: stock starts at 0 and only moves through
    production entries and supplier bills, so it must never be typed in here.
    """

    class Meta:
        model = Product
        fields = ["name", "size", "category", "default_price", "is_active"]
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Water Tank",
                    "autofocus": True,
                }
            ),
            "size": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. 1000L"}
            ),
            "category": forms.Select(attrs={"class": SELECT_CLASSES}),
            "default_price": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "0.00",
                }
            ),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }
        help_texts = {
            "size": "Leave blank if this product comes in one size only.",
            "default_price": "Used unless the customer has a negotiated price.",
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["category"].empty_label = "Select a category"

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_size(self):
        return self.cleaned_data["size"].strip()

    def clean_default_price(self):
        price = self.cleaned_data["default_price"]
        if price < 0:
            raise forms.ValidationError("Price cannot be negative.")
        return price

    def clean(self):
        """Name alone may repeat across sizes, but the same name *and* size is
        a duplicate — bill lines would become impossible to tell apart."""
        cleaned = super().clean()
        name = cleaned.get("name")
        size = cleaned.get("size")

        if name is None or size is None:
            return cleaned

        clash = Product.objects.filter(name__iexact=name, size__iexact=size)
        if self.instance.pk:
            clash = clash.exclude(pk=self.instance.pk)

        if clash.exists():
            label = f"{name} {size}".strip()
            raise forms.ValidationError(f"'{label}' already exists.")

        return cleaned


class CustomerForm(forms.ModelForm):
    """Create/edit a customer.

    `balance` is editable directly here — positive means we owe the customer,
    negative means the customer owes us. Managers and super admins both may
    set it. Bills, payments and cheques still move the balance as they always
    did; this field just lets the operator seed an opening figure and correct
    it later without going via a separate adjustment flow.

    `credit_limit` is *removed from the form* for managers, not just hidden in
    the template. A field hidden in HTML is still a field the POST can carry,
    so hiding alone would let a manager set any limit by hand. Dropping it
    means a manager's POST cannot reach the column at all: on create it takes
    the model default, and on edit the stored limit is left untouched.
    """

    class Meta:
        model = Customer
        fields = [
            "name",
            "phone",
            "email",
            "address",
            "balance",
            "credit_limit",
            "is_supplier",
            "is_active",
        ]
        labels = {
            "balance": "Opening balance",
        }
        widgets = {
            "name": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Nimal Stores",
                    "autofocus": True,
                }
            ),
            "phone": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. 077 123 4567"}
            ),
            "email": forms.EmailInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. info@example.com"}
            ),
            "address": forms.Textarea(
                attrs={
                    "class": INPUT_CLASSES,
                    "rows": 3,
                    "placeholder": "Billing or delivery address",
                }
            ),
            "balance": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "placeholder": "0.00",
                }
            ),
            "credit_limit": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "0.00",
                }
            ),
            "is_supplier": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }
        help_texts = {
            "phone": "Leave blank if you don't have one.",
            "email": "Leave blank if you don't have one.",
            "address": "Leave blank if you don't have one.",
            "balance": "Positive = we owe the customer. Negative = customer owes us. Leave 0 for a fresh account.",
            "credit_limit": "How much this customer may owe before new credit sales should be refused.",
        }

    def __init__(self, *args, is_super_admin=False, allow_balance=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not is_super_admin:
            del self.fields["credit_limit"]
        if not (is_super_admin or allow_balance):
            self.fields.pop("balance", None)

    def clean_name(self):
        """Collapse surrounding whitespace so ' Nimal ' and 'Nimal' don't read
        as two different accounts in the ledger."""
        return self.cleaned_data["name"].strip()

    def clean_phone(self):
        return self.cleaned_data["phone"].strip()

    def clean_credit_limit(self):
        # Only reachable for a super admin; managers have no such field.
        limit = self.cleaned_data["credit_limit"]
        if limit < 0:
            raise forms.ValidationError("Credit limit cannot be negative.")
        return limit


class ProductionEntryForm(forms.ModelForm):
    """Correct one production entry.

    `product` is absent: it is what was made, and pointing the entry at a
    different product is not a correction — it's two corrections, and the stock
    move would have to reverse one shelf and add to another. Delete and re-enter
    instead.

    stock_before and stock_after are snapshots the view maintains, never typed.
    """

    class Meta:
        model = ProductionEntry
        fields = ["production_date", "qty_produced", "reason"]
        labels = {
            "production_date": "Production date",
            "qty_produced": "Quantity produced",
            "reason": "Reason",
        }
        widgets = {
            # format pinned: a <input type=date> only pre-fills from an ISO
            # value, and the localised default would render the stored date as
            # an empty box.
            "production_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "qty_produced": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.001",
                    "min": "0",
                    "autofocus": True,
                }
            ),
            "reason": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Morning production run",
                    "maxlength": 500,
                }
            ),
        }
        help_texts = {
            "reason": "What this production was — e.g. Morning production run, "
            "Evening batch, Recount correction.",
        }
        error_messages = {
            "reason": {"required": "Give a reason for this production."},
        }

    def clean_qty_produced(self):
        qty = self.cleaned_data["qty_produced"]
        if qty <= 0:
            raise forms.ValidationError(
                "Quantity must be above 0. Delete the entry instead."
            )
        return qty

    def clean_production_date(self):
        production_date = self.cleaned_data["production_date"]
        # Mirrors _save_production: production can be recorded late, never early.
        if production_date > timezone.localdate():
            raise forms.ValidationError("Production can't be dated in the future.")
        return production_date

    def clean_reason(self):
        """A reason of spaces is no reason. CharField already strips, so this
        only has to reject what stripping leaves empty."""
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Give a reason for this production.")
        return reason


class SupplierQuickForm(forms.ModelForm):
    """Create a supplier from inside the supplier-bill form.

    `is_supplier` is forced rather than offered: this form only exists on a
    page that is about to bill the party as a supplier.
    """

    class Meta:
        model = Customer
        fields = ["name", "phone", "address"]
        widgets = {
            "name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Lanka Polymers"}
            ),
            "phone": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. 077 123 4567"}
            ),
            "address": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
        }

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_phone(self):
        return self.cleaned_data["phone"].strip()

    def save(self, commit=True):
        supplier = super().save(commit=False)
        supplier.is_supplier = True
        if commit:
            supplier.save()
        return supplier


class ProductQuickForm(ProductForm):
    """Create a product from inside the supplier-bill form.

    Subclasses ProductForm to inherit its duplicate name+size check — a
    shortcut on this page must not be a way around it. `is_active` is dropped
    and forced on: a product being received into stock is one being sold.
    """

    class Meta(ProductForm.Meta):
        fields = ["name", "size", "category", "default_price"]

    def save(self, commit=True):
        product = super().save(commit=False)
        product.is_active = True
        if commit:
            product.save()
        return product


class CashDrawerOutForm(forms.ModelForm):
    """Record cash leaving the drawer by hand.

    Everything here is money going out, so `txn_type` is not a field — it is
    always OUT. Money coming *in* is recorded by saving a bill, never typed.

    `kind` is not stored: CashDrawer has no account column, so which account a
    transfer went to survives only in the reason text. The per-account totals
    on the page are read from CashTransfer instead, and so do not count these.
    """

    KIND_CHOICES = [
        ("withdrawal", "Owner Withdrawal"),
        ("senovka", "Transfer to Senovka Account"),
        
    ]

    kind = forms.ChoiceField(
        choices=KIND_CHOICES,
        label="Type",
        widget=forms.Select(attrs={"class": SELECT_CLASSES}),
    )

    class Meta:
        model = CashDrawer
        fields = ["txn_date", "amount", "reason"]
        labels = {"txn_date": "Date"}
        widgets = {
            "txn_date": forms.DateInput(attrs={"class": INPUT_CLASSES, "type": "date"}),
            "amount": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "0.00",
                }
            ),
            "reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. banked at BOC Galle"}
            ),
        }

    def __init__(self, *args, drawer_balance=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.drawer_balance = drawer_balance

    def clean_reason(self):
        return self.cleaned_data["reason"].strip()

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Amount must be above 0.")

        # Cash that isn't in the drawer can't leave it. Without this the page
        # would happily report a negative pile of banknotes.
        if self.drawer_balance is not None and amount > self.drawer_balance:
            raise forms.ValidationError(
                f"Only {self.drawer_balance:,.2f} is in the drawer."
            )
        return amount

    def save(self, commit=True):
        entry = super().save(commit=False)
        entry.txn_type = CashDrawer.TxnType.OUT

        # The destination lives in the text or nowhere, so it goes in the text.
        label = dict(self.KIND_CHOICES)[self.cleaned_data["kind"]]
        note = self.cleaned_data.get("reason", "")
        entry.reason = (f"{label} — {note}" if note else label)[:255]

        if commit:
            entry.save()
        return entry


class CashDrawerInForm(forms.ModelForm):
    """Record cash coming *into* the drawer by hand.

    The mirror of CashDrawerOutForm. Everything here is money going in, so
    `txn_type` is not a field — it is always IN. Cash arriving from a bill
    is written by the bill and never typed; this form is for out-of-band
    top-ups: an owner putting cash in, a petty-cash return, a physical
    correction after a count.

    `source` is stored the same way `kind` is on the Out form — as a prefix
    on the CashDrawer.reason text, since CashDrawer has no source column.
    """

    SOURCE_CHOICES = [
        ("deposit", "Owner Deposit"),
        ("petty_return", "Petty Cash Return"),
        ("correction", "Correction — after count"),
        ("other", "Other"),
    ]

    source = forms.ChoiceField(
        choices=SOURCE_CHOICES,
        label="Source",
        widget=forms.Select(attrs={"class": SELECT_CLASSES}),
    )

    class Meta:
        model = CashDrawer
        fields = ["txn_date", "amount", "reason"]
        labels = {"txn_date": "Date", "reason": "Reason"}
        widgets = {
            "txn_date": forms.DateInput(attrs={"class": INPUT_CLASSES, "type": "date"}),
            "amount": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0.01",
                    "placeholder": "0.00",
                }
            ),
            "reason": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Owner topped up float, or ATM cashback",
                }
            ),
        }

    def clean_reason(self):
        # Required — a cash injection with no explanation is what the audit
        # log is trying to prevent.
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Reason is required.")
        return reason

    def clean_amount(self):
        amount = self.cleaned_data.get("amount") or Decimal("0")
        if amount <= 0:
            raise forms.ValidationError("Amount must be above 0.")
        return amount

    def clean_txn_date(self):
        d = self.cleaned_data["txn_date"]
        if d > timezone.localdate():
            raise forms.ValidationError("Insert can't be dated in the future.")
        return d

    def save(self, commit=True):
        entry = super().save(commit=False)
        entry.txn_type = CashDrawer.TxnType.IN

        # Source label prefixed onto reason, mirroring CashDrawerOutForm.
        label = dict(self.SOURCE_CHOICES)[self.cleaned_data["source"]]
        note = self.cleaned_data.get("reason", "")
        entry.reason = (f"{label} — {note}" if note else label)[:255]

        if commit:
            entry.save()
        return entry

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class CashDrawerEditForm(forms.ModelForm):
    """Correct a manual drawer entry.

    Only ever reaches an entry with no bill: one auto-written by a bill belongs
    to that bill's payment, and correcting it here would put the drawer out of
    step with the bill it came from. The view refuses those; this form never
    sees one.

    `txn_type` *is* editable, unlike on CashDrawerOutForm where everything is
    money going out — a withdrawal keyed as a transfer is exactly the kind of
    mistake this page exists to fix.

    No balance is reversed on save: the running balance on the list is summed
    from the rows themselves on every render, so a corrected row is simply
    counted differently next time.
    """

    edit_reason = forms.CharField(
        label="Reason for Edit",
        max_length=500,
        error_messages={
            "required": "Give a reason for this edit.",
            "max_length": "Keep the reason under 500 characters.",
        },
        widget=forms.TextInput(
            attrs={
                "class": INPUT_CLASSES,
                "placeholder": "e.g. Wrong amount keyed, Wrong date",
                "maxlength": 500,
            }
        ),
    )

    class Meta:
        model = CashDrawer
        fields = ["txn_date", "txn_type", "amount", "reason", "edit_reason"]
        labels = {
            "txn_date": "Date",
            "txn_type": "Type",
            "reason": "Description",
        }
        widgets = {
            # format pinned: see ProductionEntryForm — a bound <input type=date>
            # renders empty unless the value is ISO.
            "txn_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "txn_type": forms.Select(attrs={"class": SELECT_CLASSES}),
            "amount": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0"}
            ),
            "reason": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Owner Withdrawal — school fees",
                }
            ),
        }
        help_texts = {
            "reason": "What this entry was for. Shown in the log.",
        }

    def __init__(self, *args, drawer_balance=None, **kwargs):
        super().__init__(*args, **kwargs)
        #: The drawer with this entry left out — what it would hold if this row
        #: didn't exist. An edited 'out' can't take more than that.
        self.fields["txn_type"].choices = [(key, label) for key, label in CashDrawer.TxnType.choices if key in {"in", "out", "transfer"}]
        self.drawer_balance = drawer_balance

    def clean_reason(self):
        return self.cleaned_data["reason"].strip()

    def clean_edit_reason(self):
        reason = self.cleaned_data["edit_reason"].strip()
        if not reason:
            raise forms.ValidationError("Give a reason for this edit.")
        return reason

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Amount must be above 0.")
        return amount

    def clean(self):
        """Cash that isn't in the drawer still can't leave it.

        The same rule CashDrawerOutForm applies on the way in, checked here
        against the drawer minus this entry — editing a 500 withdrawal up to
        5000 has to be judged as if the 500 had never been taken.

        In clean(), not clean_amount(): the answer depends on txn_type too, and
        field cleaning runs in field order, so txn_type isn't known yet.
        """
        cleaned = super().clean()

        amount = cleaned.get("amount")
        txn_type = cleaned.get("txn_type")
        if amount is None or txn_type is None or self.drawer_balance is None:
            return cleaned

        if txn_type != CashDrawer.TxnType.IN and amount > self.drawer_balance:
            self.add_error(
                "amount",
                f"Only {self.drawer_balance:,.2f} would be in the drawer without "
                f"this entry.",
            )

        return cleaned


class CashDrawerAdjustForm(forms.Form):
    """Correct the drawer to match a physical cash count.

    Super admin only. Nothing stores the drawer's balance — it is always
    summed from the CashDrawer rows — so "adjusting" it means writing the one
    row that makes that sum equal what was actually counted. The field is the
    counted amount itself (what's in front of whoever is counting), not the
    difference; the delta is worked out here and written as a plain IN/OUT
    entry, same as any other manual row.
    """

    adjustment_date = forms.DateField(
        label="Adjustment date",
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"class": INPUT_CLASSES, "type": "date"},
        ),
        error_messages={"required": "Choose the date of the adjustment."},
    )
    actual_amount = forms.DecimalField(
        label="Actual cash counted",
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={
                "class": INPUT_CLASSES,
                "step": "0.01",
                "min": "0",
                "placeholder": "0.00",
            }
        ),
    )
    reason = forms.CharField(
        label="Reason",
        max_length=255,
        widget=forms.TextInput(
            attrs={
                "class": INPUT_CLASSES,
                "placeholder": "e.g. Physical count on 1 Oct — drawer was short",
            }
        ),
    )

    def __init__(self, *args, balance_as_of=None, **kwargs):
        super().__init__(*args, **kwargs)
        #: Callable(date) -> the drawer balance at the end of that date. The
        #: count is a statement about one day, so it is judged against what the
        #: drawer held then, not against today's total. Passed in by the view
        #: so the form never has to know how the balance is summed.
        self.balance_as_of = balance_as_of or (lambda _date: Decimal("0"))
        self.drawer_balance = Decimal("0")

    def clean_adjustment_date(self):
        d = self.cleaned_data["adjustment_date"]
        if d > timezone.localdate():
            raise forms.ValidationError("Adjustment can't be dated in the future.")
        return d

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Give a reason for the adjustment.")
        return reason

    def clean(self):
        cleaned = super().clean()
        adj_date = cleaned.get("adjustment_date")
        actual = cleaned.get("actual_amount")
        if adj_date is None or actual is None:
            return cleaned

        self.drawer_balance = self.balance_as_of(adj_date)
        if actual == self.drawer_balance:
            # Attached to the field (not None) so it renders with the same
            # .form-error class the other drawer forms use for cross-field
            # checks — the page's reopen-modal-on-error script keys off that.
            self.add_error(
                "actual_amount",
                f"That already matches the balance on "
                f"{adj_date:%d %b %Y} ({self.drawer_balance:,.2f}) — "
                f"nothing to adjust.",
            )
        return cleaned

    @property
    def delta(self):
        """Positive = cash to add (IN), negative = cash to remove (OUT)."""
        return self.cleaned_data["actual_amount"] - self.drawer_balance

    def save(self):
        delta = self.delta
        entry = CashDrawer(
            txn_date=self.cleaned_data["adjustment_date"],
            txn_type=CashDrawer.TxnType.IN if delta > 0 else CashDrawer.TxnType.OUT,
            amount=abs(delta),
            reason=f"Balance adjustment — {self.cleaned_data['reason']}"[:255],
        )
        entry.save()
        return entry


class ChequeForm(forms.ModelForm):
    """Correct a cheque's details.

    `customer` and `payment` are absent: a cheque belongs to the payment that
    brought it in, and moving it to someone else's account is not a
    correction. Changing `amount` or `status` moves the customer's balance —
    the view works out by how much.
    """

    received_date_change_reason = forms.CharField(
        required=False,
        max_length=500,
        label="Reason for received-date change",
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )
    amount_change_reason = forms.CharField(
        required=False,
        max_length=500,
        label="Reason for amount change",
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )

    class Meta:
        model = Cheque
        fields = [
            "cheque_no",
            "bank_name",
            "branch",
            "acc_no",
            "amount",
            "received_date",
            "maturity_date",
            "status",
            "bounce_new_date",
        ]
        widgets = {
            "cheque_no": forms.TextInput(attrs={"class": INPUT_CLASSES, "autofocus": True}),
            "bank_name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. BOC"}
            ),
            "branch": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "acc_no": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "amount": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0"}
            ),
            "received_date": forms.DateInput(
                attrs={"class": INPUT_CLASSES, "type": "date"}
            ),
            "maturity_date": forms.DateInput(
                attrs={"class": INPUT_CLASSES, "type": "date"}
            ),
            "status": forms.Select(attrs={"class": SELECT_CLASSES}),
            "bounce_new_date": forms.DateInput(
                attrs={"class": INPUT_CLASSES, "type": "date"}
            ),
        }
        help_texts = {
            "bounce_new_date": "The date the customer agreed to re-present it.",
            "amount": "Changing this moves the customer's balance by the difference.",
        }
        labels = {
            # The field is still named bounce_new_date (renaming it needs a
            # migration), but "Bounce new date" — Django's auto-generated
            # label from that name — is user-facing, so it's spelled out here
            # to match the "Returned" terminology used everywhere else.
            "bounce_new_date": "New Expected Date",
        }

    def clean_cheque_no(self):
        return self.cleaned_data["cheque_no"].strip()

    def clean_bank_name(self):
        return self.cleaned_data["bank_name"].strip()

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Cheque amount must be above 0.")
        return amount

    def clean(self):
        cleaned = super().clean()

        received = cleaned.get("received_date")
        maturity = cleaned.get("maturity_date")
        if received and maturity and maturity < received:
            self.add_error(
                "maturity_date", "Maturity date cannot be before the received date."
            )

        if (
            received
            and self.instance.pk
            and received != self.instance.received_date
            and not cleaned.get("received_date_change_reason", "").strip()
        ):
            self.add_error(
                "received_date_change_reason",
                "A reason is required when changing the received date.",
            )

        amount = cleaned.get("amount")
        if (
            amount is not None
            and self.instance.pk
            and amount != self.instance.amount
            and not cleaned.get("amount_change_reason", "").strip()
        ):
            self.add_error(
                "amount_change_reason",
                "A reason is required when changing the payment amount.",
            )

        # A returned cheque without a re-presentation date is a dead end: the
        # cheque list has nothing to chase it by.
        if cleaned.get("status") == Cheque.Status.BOUNCED and not cleaned.get(
            "bounce_new_date"
        ):
            self.add_error(
                "bounce_new_date", "A returned cheque needs a new expected date."
            )

        return cleaned


class BillEditReasonForm(forms.Form):
    """The gate in front of the bill edit form: when, and why.

    Asked before the bill is on screen rather than alongside it, so the reason
    is what the biller came to do rather than something typed to get past a
    validation error on the way out.
    """

    edit_date = forms.DateField(
        label="Edit Date",
        error_messages={
            "required": "Enter the date of this edit.",
            "invalid": "Enter a valid date.",
        },
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"type": "date", "class": INPUT_CLASSES},
        ),
    )
    reason = forms.CharField(
        label="Reason for Edit (optional)",
        max_length=500,
        required=False,
        error_messages={
            "max_length": "Keep the reason under 500 characters.",
        },
        widget=forms.TextInput(
            attrs={
                "class": INPUT_CLASSES,
                "placeholder": "e.g. Wrong qty entered, Price correction",
                "autofocus": True,
                "maxlength": 500,
            }
        ),
    )

    def clean_reason(self):
        """Optional. Normalised to stripped text (possibly empty) so a
        spaces-only reason is stored as blank rather than whitespace."""
        return self.cleaned_data["reason"].strip()


class CustomerPriceForm(forms.Form):
    """Validates one price save from a price table's AJAX call.

    Field names mirror the POST keys the tables send. A plain Form, not a
    ModelForm: (customer, product) is unique_together, so a ModelForm would
    reject a re-price of an existing pair as a duplicate instead of updating
    it. The view resolves create-vs-update itself.
    """

    customer_id = forms.ModelChoiceField(
        queryset=Customer.objects.all(),
        error_messages={
            "required": "Missing customer.",
            "invalid_choice": "That customer no longer exists.",
        },
    )
    product_id = forms.ModelChoiceField(
        queryset=Product.objects.all(),
        error_messages={
            "required": "Missing product.",
            "invalid_choice": "That product no longer exists.",
        },
    )
    # Mirrors CustomerPrice.unit_price, so anything the column can't hold is
    # rejected with a message instead of raising at save().
    unit_price = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0"),
        error_messages={
            "required": "Enter a price.",
            "invalid": "Enter a valid number.",
            "min_value": "Price cannot be negative.",
            "max_decimal_places": "Use at most 2 decimal places.",
            "max_digits": "That price is too large.",
        },
    )

    def first_error(self):
        """The one message the row shows beneath its input."""
        for messages in self.errors.values():
            return messages[0]
        return "Could not save."


class CustomerBalanceAdjustmentForm(forms.ModelForm):
    """One manual balance adjustment for a customer.

    Rendered inside a modal on the customer detail page. `customer` and
    `adjusted_by` are set by the view — the caller already knows who and where
    — so this only asks for the four figures the operator supplies.
    """

    class Meta:
        model = CustomerBalanceAdjustment
        fields = ["adjustment_date", "adjustment_type", "amount", "reason"]
        labels = {
            "adjustment_date": "Adjustment date",
            "adjustment_type": "Type",
            "amount": "Amount",
            "reason": "Reason",
        }
        widgets = {
            "adjustment_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "adjustment_type": forms.RadioSelect(),
            "amount": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0.01",
                    "placeholder": "0.00",
                }
            ),
            "reason": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Opening balance, off-book credit, correction",
                    "maxlength": 500,
                }
            ),
        }
        error_messages = {
            "reason": {"required": "Give a reason for this adjustment."},
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get("adjustment_date") and not self.instance.pk:
            self.initial["adjustment_date"] = timezone.localdate()
        if not self.initial.get("adjustment_type") and not self.instance.pk:
            self.initial["adjustment_type"] = CustomerBalanceAdjustment.Type.CREDIT

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError(
                "Amount must be above 0. Switch the type instead of using a negative."
            )
        return amount

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Give a reason for this adjustment.")
        return reason

    def first_error(self):
        for messages in self.errors.values():
            return messages[0]
        return "Could not save."


class PaymentEditForm(forms.Form):
    paid_date = forms.DateField(
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date", "class": INPUT_CLASSES}),
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(attrs={"step": "0.01", "min": "0.01", "class": INPUT_CLASSES}),
    )
    reason = forms.CharField(
        max_length=500,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Reason for Change is required.")
        return reason


class OpeningBalanceEditForm(forms.Form):
    opening_date = forms.DateField(
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(attrs={"type": "date", "class": INPUT_CLASSES}),
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        widget=forms.NumberInput(
            attrs={"step": "0.01", "class": INPUT_CLASSES}
        ),
    )
    reason = forms.CharField(
        max_length=500,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )

    def clean_reason(self):
        reason = self.cleaned_data["reason"].strip()
        if not reason:
            raise forms.ValidationError("Reason for Change is required.")
        return reason


class BillPaymentForm(forms.Form):
    """Record a follow-up payment against a bill that was left outstanding.

    Not a ModelForm: a single payment on the source bill is one Payment row
    (cash) OR one Payment + one Cheque row (cheque). The `method` field decides
    which fields are actually required, so a plain Form with per-method
    validation is simpler than layering a modelform on top.

    Bound to `bill` at __init__ so the amount can be checked against what is
    actually still owed — anything larger is refused with the exact figure, not
    a generic 'too much'.
    """

    payment_date = forms.DateField(
        initial=timezone.localdate,
        widget=forms.DateInput(format="%Y-%m-%d", attrs={"class": INPUT_CLASSES, "type": "date"}),
    )

    def clean_payment_date(self):
        value = self.cleaned_data["payment_date"]
        if value > timezone.localdate():
            raise forms.ValidationError("A payment date cannot be in the future.")
        return value

    METHOD_CHOICES = [
        (Payment.Method.CASH, "Cash"),
        (Payment.Method.CHEQUE, "Cheque"),
    ]

    method = forms.ChoiceField(
        choices=METHOD_CHOICES,
        widget=forms.RadioSelect(),
        initial=Payment.Method.CASH,
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0.01"),
        widget=forms.NumberInput(
            attrs={
                "class": INPUT_CLASSES,
                "step": "0.01",
                "min": "0.01",
                "placeholder": "0.00",
            }
        ),
    )
    cash_account = forms.ChoiceField(
        choices=[("", "Physical drawer")] + list(Payment.Account.choices),
        required=False,
        widget=forms.Select(attrs={"class": SELECT_CLASSES}),
    )

    # Cheque-only fields. All optional at the field level; `clean` promotes
    # them to required when method='cheque'. That way a cash-only submission
    # is not tripped up by empty cheque fields the operator never touched.
    cheque_no = forms.CharField(
        max_length=50, required=False,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )
    bank_name = forms.CharField(
        max_length=100, required=False,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. BOC"}),
    )
    branch = forms.CharField(
        max_length=100, required=False,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )
    acc_no = forms.CharField(
        max_length=50, required=False,
        widget=forms.TextInput(attrs={"class": INPUT_CLASSES}),
    )
    received_date = forms.DateField(
        required=False,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"class": INPUT_CLASSES, "type": "date"},
        ),
    )
    maturity_date = forms.DateField(
        required=False,
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"class": INPUT_CLASSES, "type": "date"},
        ),
    )

    def __init__(self, *args, bill=None, **kwargs):
        super().__init__(*args, **kwargs)
        # Bill is the reference for the remaining-balance check below. The
        # view has already refused to open this form for a walk-in, a
        # cancelled bill or a settled one — the check here is only for the
        # amount, which the operator types.
        self.bill = bill
        if not self.initial.get("received_date"):
            self.initial["received_date"] = timezone.localdate()

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if self.bill is not None and amount > self.bill.remaining_balance:
            raise forms.ValidationError(
                f"That is more than the {self.bill.remaining_balance:,.2f} still "
                f"outstanding on this bill."
            )
        return amount

    def clean(self):
        cleaned = super().clean()
        method = cleaned.get("method")

        if method == Payment.Method.CHEQUE:
            cleaned["received_date"] = cleaned.get("payment_date")
            required = {
                "cheque_no": "Cheque number is required.",
                "bank_name": "Bank name is required.",
                "received_date": "Received date is required.",
                "maturity_date": "Maturity date is required.",
            }
            for field, message in required.items():
                if not cleaned.get(field):
                    self.add_error(field, message)

            received = cleaned.get("received_date")
            maturity = cleaned.get("maturity_date")
            if received and maturity and maturity < received:
                self.add_error(
                    "maturity_date",
                    "Maturity date cannot be before the received date.",
                )

        return cleaned

    def first_error(self):
        for messages in self.errors.values():
            return messages[0]
        return "Could not save."


class PaymentBreakdownForm(forms.Form):
    """Existing cash/cheque validation retained for supplier bill payments."""

    METHOD_CHOICES = [
        ("cash", "Cash"),
        ("cheque", "Cheque"),
        ("mixed", "Mixed"),
    ]

    method = forms.ChoiceField(
        choices=METHOD_CHOICES,
        widget=forms.RadioSelect(),
        initial="cash",
    )
    cash_amount = forms.DecimalField(
        max_digits=12, decimal_places=2, required=False,
        min_value=Decimal("0"),
        widget=forms.NumberInput(
            attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}
        ),
    )
    cash_account = forms.ChoiceField(
        choices=[("", "Physical drawer")] + list(Payment.Account.choices),
        required=False,
        widget=forms.Select(attrs={"class": SELECT_CLASSES}),
    )
    # JSON list of {cheque_no, bank_name, branch, acc_no, amount,
    # received_date, maturity_date}. The template's JS collects the rows into
    # this hidden field on submit — matches how _bill_form does cheque rows.
    cheques_json = forms.CharField(required=False, widget=forms.HiddenInput())
    # The day the money was received. Required, pre-filled with today; the
    # ledger, cash drawer and payment rows are all dated by it.
    settlement_date = forms.DateField(
        error_messages={"required": "Select the settlement date."},
        widget=forms.DateInput(
            format="%Y-%m-%d", attrs={"class": INPUT_CLASSES, "type": "date"}
        ),
    )

    def __init__(self, *args, customer=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.customer = customer
        self.parsed_cheques = []
        if "settlement_date" in self.fields:
            today = timezone.localdate()
            self.fields["settlement_date"].widget.attrs["max"] = today.isoformat()
            if not self.is_bound:
                self.initial.setdefault("settlement_date", today)

    def clean_settlement_date(self):
        d = self.cleaned_data["settlement_date"]
        if d > timezone.localdate():
            raise forms.ValidationError("Settlement date can't be in the future.")
        return d

    def clean(self):
        cleaned = super().clean()
        method = cleaned.get("method") or "cash"

        # ---- cheques ----
        raw = cleaned.get("cheques_json") or ""
        if raw.strip():
            try:
                items = json.loads(raw)
            except (ValueError, TypeError):
                raise forms.ValidationError("Cheque list is malformed.")
            if not isinstance(items, list):
                raise forms.ValidationError("Cheque list is malformed.")

            for index, row in enumerate(items, start=1):
                if not isinstance(row, dict):
                    raise forms.ValidationError(f"Cheque {index}: malformed row.")
                cheque = self._read_one_cheque(row, index)
                self.parsed_cheques.append(cheque)

        cash_amount = cleaned.get("cash_amount") or Decimal("0")
        cheque_total = sum((c["amount"] for c in self.parsed_cheques), Decimal("0"))

        # ---- per-method validation ----
        if method == "cash":
            if cash_amount <= 0:
                self.add_error("cash_amount", "Cash amount must be above 0.")
            if self.parsed_cheques:
                raise forms.ValidationError(
                    "Cash method — remove the cheques or switch to Mixed."
                )

        elif method == "cheque":
            if not self.parsed_cheques:
                raise forms.ValidationError("Add at least one cheque.")
            if cash_amount > 0:
                raise forms.ValidationError(
                    "Cheque method — clear the cash box or switch to Mixed."
                )

        elif method == "mixed":
            if cash_amount <= 0:
                self.add_error("cash_amount", "Mixed payment needs a cash amount above 0.")
            if not self.parsed_cheques:
                raise forms.ValidationError("Mixed payment needs at least one cheque.")

        # ---- cash account, if cash is being tendered ----
        account = cleaned.get("cash_account") or ""
        valid_accounts = {v for v, _ in Payment.Account.choices}
        if account and account not in valid_accounts:
            self.add_error("cash_account", "Choose a valid account.")

        total = cash_amount + cheque_total
        if total <= 0:
            raise forms.ValidationError("Nothing to settle.")

        cleaned["_cash_amount"] = cash_amount
        cleaned["_cheque_total"] = cheque_total
        cleaned["_total_paid"] = total
        return cleaned

    def _read_one_cheque(self, row, index):
        """Validate one cheque dict and return it cleaned up."""
        def _s(key):
            return str(row.get(key) or "").strip()

        cheque_no = _s("cheque_no")
        bank_name = _s("bank_name")
        if not cheque_no:
            raise forms.ValidationError(f"Cheque {index}: number is required.")
        if not bank_name:
            raise forms.ValidationError(f"Cheque {index}: bank name is required.")

        try:
            amount = Decimal(str(row.get("amount") or "").strip())
        except (InvalidOperation, TypeError):
            raise forms.ValidationError(f"Cheque {index}: amount must be a number.")
        if amount <= 0:
            raise forms.ValidationError(f"Cheque {index}: amount must be above 0.")

        received = parse_date(_s("received_date"))
        maturity = parse_date(_s("maturity_date"))
        if received is None:
            raise forms.ValidationError(f"Cheque {index}: received date is required.")
        if maturity is None:
            raise forms.ValidationError(f"Cheque {index}: maturity date is required.")
        if maturity < received:
            raise forms.ValidationError(
                f"Cheque {index}: maturity date cannot be before the received date."
            )

        return {
            "cheque_no": cheque_no,
            "bank_name": bank_name,
            "branch": _s("branch"),
            "acc_no": _s("acc_no"),
            "amount": amount.quantize(Decimal("0.01")),
            "received_date": received,
            "maturity_date": maturity,
        }

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class CustomerSettlementForm(PaymentBreakdownForm):
    """A single account settlement, with independently validated method amounts."""
    method = forms.ChoiceField(choices=[("cash", "Cash"), ("cheque", "Cheque"),
        ("transfer", "Bank transfer"), ("mixed", "Mixed")], widget=forms.RadioSelect(), initial="cash")
    request_token = forms.UUIDField(widget=forms.HiddenInput())
    note = forms.CharField(label="Settlement note", strip=False, max_length=5000,
        widget=forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 3}))
    notice = forms.CharField(label="Payment notice / description", strip=False, max_length=5000,
        widget=forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 3}))
    bank_amount = forms.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0"), required=False,
        widget=forms.NumberInput(attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0"}))
    bank_account = forms.ChoiceField(choices=list(Payment.Account.choices), required=False,
        widget=forms.Select(attrs={"class": SELECT_CLASSES}))
    bank_name = forms.CharField(max_length=100, required=False, widget=forms.TextInput(attrs={"class": INPUT_CLASSES}))
    bank_reference = forms.CharField(max_length=150, required=False, widget=forms.TextInput(attrs={"class": INPUT_CLASSES}))
    correction_reason = forms.CharField(required=False, max_length=1000,
        widget=forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}))

    def __init__(self, *args, correcting=False, **kwargs):
        import uuid
        super().__init__(*args, **kwargs)
        self.fields["correction_reason"].required = correcting
        if not self.is_bound:
            self.initial.setdefault("request_token", uuid.uuid4())

    def clean(self):
        # Supplier and bill payment forms retain their existing rules.
        cleaned = forms.Form.clean(self)
        for field in ("note", "notice"):
            if not (cleaned.get(field) or "").strip():
                self.add_error(field, "This field is required.")
        cash = cleaned.get("cash_amount") or Decimal("0")
        bank = cleaned.get("bank_amount") or Decimal("0")
        try:
            items = json.loads(cleaned.get("cheques_json") or "[]")
        except (ValueError, TypeError):
            raise forms.ValidationError("Cheque list is malformed.")
        if not isinstance(items, list) or len(items) > 100:
            raise forms.ValidationError("Enter a valid list of up to 100 cheques.")
        self.parsed_cheques = []
        for index, row in enumerate(items, 1):
            if not isinstance(row, dict):
                raise forms.ValidationError(f"Cheque {index}: malformed row.")
            amount = forms.DecimalField(max_digits=12, decimal_places=2, min_value=Decimal("0.01")).clean(row.get("amount"))
            maturity = forms.DateField().clean(row.get("maturity_date"))
            received = cleaned.get("settlement_date")
            if received and maturity < received:
                raise forms.ValidationError(f"Cheque {index}: maturity cannot be before the settlement date.")
            cheque = {"amount": amount, "received_date": received, "maturity_date": maturity}
            for name, length, required in [("cheque_no",50,True),("bank_name",100,True),("branch",100,False),("acc_no",50,False)]:
                cheque[name] = forms.CharField(max_length=length, required=required).clean(row.get(name))
            cheque["_original_id"] = forms.IntegerField(required=False, min_value=1).clean(row.get("original_cheque_id"))
            self.parsed_cheques.append(cheque)
        cheque_total = sum((c["amount"] for c in self.parsed_cheques), Decimal("0"))
        amounts = {"cash": cash, "cheque": cheque_total, "transfer": bank}
        method = cleaned.get("method")
        positive = [key for key, amount in amounts.items() if amount > 0]
        if method == "mixed":
            if len(positive) < 2:
                raise forms.ValidationError("Mixed payments need amounts for at least two payment methods.")
        elif method in amounts and positive != [method]:
            raise forms.ValidationError("Enter an amount for the selected method only, or choose Mixed.")
        if bank:
            for name in ("bank_name", "bank_reference", "bank_account"):
                if not cleaned.get(name):
                    self.add_error(name, "Required for a bank transfer.")
        total = cash + bank + cheque_total
        if total <= 0 or total > Decimal("9999999999.99"):
            raise forms.ValidationError("Enter a settlement total between 0.01 and 9,999,999,999.99.")
        cleaned.update(_cash_amount=cash, _bank_amount=bank, _cheque_total=cheque_total, _total_paid=total)
        return cleaned


class SupplierBillPaymentForm(PaymentBreakdownForm):
    """Pay a supplier bill — the money-out mirror of CustomerSettlementForm.

    Same Cash / Cheque / Mixed shape, same validation, same overpayment
    allowance (the excess lands as credit against the supplier, exactly like
    a customer settlement does). Nothing about the parent's `clean()` is
    specific to money coming in, so this is a plain subclass; the view is
    what tells the two apart by which allocator it calls afterwards.
    """

    # Supplier payments keep their existing (today-dated) behaviour.
    settlement_date = None
    discount_type = forms.ChoiceField(
        choices=[("amount", "Amount"), ("percent", "Percent")],
        initial="amount",
        widget=forms.HiddenInput(),
    )
    discount_value = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        min_value=Decimal("0"),
        required=False,
        widget=forms.NumberInput(
            attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0"}
        ),
    )
    discount_reason = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(
            attrs={"class": INPUT_CLASSES, "placeholder": "Why is this discount given?"}
        ),
    )

    def __init__(self, *args, remaining_balance=Decimal("0"), **kwargs):
        self.remaining_balance = remaining_balance
        super().__init__(*args, **kwargs)

    def clean(self):
        cleaned = super().clean()
        discount_type = cleaned.get("discount_type") or "amount"
        value = cleaned.get("discount_value") or Decimal("0")
        if discount_type == "percent":
            if value > Decimal("100"):
                self.add_error("discount_value", "A percentage discount can't exceed 100%.")
            percent = value
            amount = (self.remaining_balance * value / Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
        else:
            percent = Decimal("0")
            amount = value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        if amount > self.remaining_balance:
            self.add_error("discount_value", "The discount can't exceed the remaining balance.")
        if amount > 0 and not (cleaned.get("discount_reason") or "").strip():
            self.add_error("discount_reason", "Give a reason for the discount.")

        total_paid = cleaned.get("_total_paid", Decimal("0"))
        if amount > 0 and total_paid + amount > self.remaining_balance:
            raise forms.ValidationError(
                "Payment plus discount can't exceed the remaining bill balance."
            )

        cleaned["_discount_amount"] = amount
        cleaned["_discount_percent"] = percent
        cleaned["discount_reason"] = (cleaned.get("discount_reason") or "").strip()
        return cleaned


class PettyCashExpenseForm(forms.ModelForm):
    """One expense out of the tin.

    `fund` and `added_by` are set by the view — the caller already knows the
    month and who is logged in — so this only asks for the operator inputs.
    entry_type is fixed to EXPENSE by the view path; reimbursements have
    their own model, not this one.
    """

    class Meta:
        model = PettyCashEntry
        fields = ["date", "description", "category", "amount", "receipt_no", "edit_reason"]
        labels = {
            "date": "Date",
            "description": "Description",
            "category": "Category",
            "amount": "Amount",
            "receipt_no": "Receipt no",
            "edit_reason": "Reason for edit",
        }
        widgets = {
            "date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "description": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Fuel for delivery run"}
            ),
            "category": forms.Select(attrs={"class": SELECT_CLASSES}),
            "amount": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0.01", "placeholder": "0.00"}
            ),
            "receipt_no": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "optional"}
            ),
            "edit_reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Why this correction?", "maxlength": 500}
            ),
        }

    def __init__(self, *args, require_edit_reason=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not require_edit_reason:
            # Only shown on the edit modal — on create the field would just
            # sit blank and confuse the operator.
            self.fields.pop("edit_reason", None)
        if not self.initial.get("date") and not self.instance.pk:
            self.initial["date"] = timezone.localdate()
        if not self.initial.get("category") and not self.instance.pk:
            self.initial["category"] = PettyCashEntry.Category.OTHER

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Amount must be above 0.")
        return amount

    def clean_description(self):
        description = (self.cleaned_data.get("description") or "").strip()
        if not description:
            raise forms.ValidationError("Description is required.")
        return description

    def clean_edit_reason(self):
        reason = (self.cleaned_data.get("edit_reason") or "").strip()
        if "edit_reason" in self.fields and not reason:
            raise forms.ValidationError("Give a reason for this edit.")
        return reason

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class PettyCashReimbursementForm(forms.ModelForm):
    """One top-up of the tin. `fund` and `added_by` are set by the view."""

    class Meta:
        model = PettyCashReimbursement
        fields = ["date", "amount", "reason", "given_by", "edit_reason"]
        labels = {
            "date": "Date",
            "amount": "Amount",
            "reason": "Reason",
            "given_by": "Given by",
            "edit_reason": "Reason for edit",
        }
        widgets = {
            "date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "amount": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0.01", "placeholder": "0.00"}
            ),
            "reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Weekly top-up from office cash"}
            ),
            "given_by": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Who handed over the cash"}
            ),
            "edit_reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Why this correction?", "maxlength": 500}
            ),
        }

    def __init__(self, *args, require_edit_reason=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not require_edit_reason:
            self.fields.pop("edit_reason", None)
        if not self.initial.get("date") and not self.instance.pk:
            self.initial["date"] = timezone.localdate()

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError("Amount must be above 0.")
        return amount

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Reason is required.")
        return reason

    def clean_given_by(self):
        given_by = (self.cleaned_data.get("given_by") or "").strip()
        if not given_by:
            raise forms.ValidationError("Say who gave the cash.")
        return given_by

    def clean_edit_reason(self):
        reason = (self.cleaned_data.get("edit_reason") or "").strip()
        if "edit_reason" in self.fields and not reason:
            raise forms.ValidationError("Give a reason for this edit.")
        return reason

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class MaterialSupplierForm(forms.ModelForm):
    class Meta:
        model = MaterialSupplier
        fields = ["name", "phone", "address", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Sunil Resin Traders"}),
            "phone": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. 077 123 4567"}),
            "address": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Name is required.")
        return name

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class MaterialForm(forms.ModelForm):
    class Meta:
        model = Material
        fields = ["name", "unit", "default_unit_price", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. HDPE resin"}),
            "unit": forms.Select(attrs={"class": SELECT_CLASSES}),
            "default_unit_price": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}
            ),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Name is required.")
        return name

    def clean_default_unit_price(self):
        price = self.cleaned_data.get("default_unit_price") or Decimal("0")
        if price < 0:
            raise forms.ValidationError("Price cannot be negative.")
        return price

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class SupplierOrderHeaderForm(forms.ModelForm):
    supplier = forms.ModelChoiceField(
        queryset=Customer.objects.none(),
        empty_label="Select a supplier",
        widget=forms.Select(attrs={"class": SELECT_CLASSES}),
    )

    class Meta:
        model = SupplierOrder
        fields = ["supplier", "order_date", "discount_percent", "notes"]
        widgets = {
            "supplier": forms.Select(attrs={"class": SELECT_CLASSES}),
            "order_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "discount_percent": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.01",
                    "min": "0",
                    "max": "100",
                    "placeholder": "0",
                }
            ),
            "notes": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        suppliers = Customer.objects.filter(is_supplier=True, is_active=True)
        if self.instance and self.instance.pk and self.instance.supplier_id:
            suppliers = Customer.objects.filter(
                Q(is_supplier=True, is_active=True)
                | Q(pk=self.instance.supplier_id)
            )
        self.fields["supplier"].queryset = suppliers
        if not self.initial.get("order_date") and not self.instance.pk:
            self.initial["order_date"] = timezone.localdate()

    def clean_order_date(self):
        order_date = self.cleaned_data["order_date"]
        if order_date > timezone.localdate():
            raise forms.ValidationError("Order date can't be in the future.")
        return order_date

    def clean_discount_percent(self):
        discount_percent = self.cleaned_data["discount_percent"]
        if discount_percent < 0 or discount_percent > 100:
            raise forms.ValidationError("Discount must be between 0 and 100%.")
        return discount_percent


class MaterialPurchaseHeaderForm(forms.ModelForm):
    """Just the header fields of a purchase — items ride in as JSON in the
    same POST and are handled by the view. `created_by` is set by the view."""

    class Meta:
        model = MaterialPurchase
        fields = ["supplier", "purchase_date", "invoice_no", "notes", "edit_reason"]
        widgets = {
            "supplier": forms.Select(attrs={"class": SELECT_CLASSES}),
            "purchase_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "invoice_no": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Supplier's invoice reference (optional)"}
            ),
            "notes": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
            "edit_reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Why this correction?", "maxlength": 500}
            ),
        }

    def __init__(self, *args, require_edit_reason=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not require_edit_reason:
            self.fields.pop("edit_reason", None)
        # Active suppliers only, unless editing a purchase whose supplier has
        # since been deactivated — the operator should still be able to save
        # corrections without losing the row's own supplier.
        active = MaterialSupplier.objects.filter(is_active=True)
        if self.instance and self.instance.pk and self.instance.supplier_id:
            active = MaterialSupplier.objects.filter(
                Q(is_active=True) | Q(pk=self.instance.supplier_id)
            )
        self.fields["supplier"].queryset = active
        if not self.initial.get("purchase_date") and not self.instance.pk:
            self.initial["purchase_date"] = timezone.localdate()

    def clean_purchase_date(self):
        purchase_date = self.cleaned_data["purchase_date"]
        if purchase_date > timezone.localdate():
            raise forms.ValidationError("Purchase can't be dated in the future.")
        return purchase_date

    def clean_edit_reason(self):
        reason = (self.cleaned_data.get("edit_reason") or "").strip()
        if "edit_reason" in self.fields and not reason:
            raise forms.ValidationError("Give a reason for this edit.")
        return reason

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class MaterialWeighEntryForm(forms.ModelForm):
    """One trip to the scale. `purchase_item` and `submitted_by` are set by
    the view."""

    class Meta:
        model = MaterialWeighEntry
        fields = ["weigh_date", "weighed_qty", "checked_by"]
        widgets = {
            "weigh_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "weighed_qty": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.001", "min": "0.001", "placeholder": "0.000"}
            ),
            "checked_by": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Store hand at the scale"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get("weigh_date") and not self.instance.pk:
            self.initial["weigh_date"] = timezone.localdate()

    def clean_weighed_qty(self):
        qty = self.cleaned_data.get("weighed_qty") or Decimal("0")
        if qty <= 0:
            raise forms.ValidationError("Weighed quantity must be above 0.")
        return qty

    def clean_checked_by(self):
        checked_by = (self.cleaned_data.get("checked_by") or "").strip()
        if not checked_by:
            raise forms.ValidationError("Say who checked the weight.")
        return checked_by

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class VehicleForm(forms.ModelForm):
    class Meta:
        model = Vehicle
        fields = ["name", "registration_no", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Lorry — WP ABC 1234"}),
            "registration_no": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. WP ABC 1234"}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Name is required.")
        return name

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class RiderForm(forms.ModelForm):
    class Meta:
        model = Rider
        fields = ["name", "phone", "is_active"]
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Nimal"}),
            "phone": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. 077 123 4567"}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Name is required.")
        return name

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class VehicleTripForm(forms.ModelForm):
    """One trip. `added_by` is set by the view.

    The vehicle and rider dropdowns default to active only. On edit, whichever
    vehicle or rider the row already points at is kept in the queryset even
    if it has since been deactivated — the operator should be able to correct
    an old trip without losing its own references.
    """

    class Meta:
        model = VehicleTrip
        fields = ["trip_date", "vehicle", "rider", "from_location", "to_location", "start_km", "end_km", "purpose"]
        widgets = {
            "trip_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "vehicle": forms.Select(attrs={"class": SELECT_CLASSES}),
            "rider": forms.Select(attrs={"class": SELECT_CLASSES}),
            "from_location": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Yard"}),
            "to_location": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Kandy"}),
            "start_km": forms.NumberInput(attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}),
            "end_km": forms.NumberInput(attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}),
            "purpose": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Delivery to customer"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get("trip_date") and not self.instance.pk:
            self.initial["trip_date"] = timezone.localdate()

        vehicles = Vehicle.objects.filter(is_active=True)
        riders = Rider.objects.filter(is_active=True)
        if self.instance and self.instance.pk:
            if self.instance.vehicle_id:
                vehicles = Vehicle.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.vehicle_id)
                )
            if self.instance.rider_id:
                riders = Rider.objects.filter(
                    Q(is_active=True) | Q(pk=self.instance.rider_id)
                )
        self.fields["vehicle"].queryset = vehicles
        self.fields["rider"].queryset = riders

    def clean(self):
        cleaned = super().clean()
        start_km = cleaned.get("start_km")
        end_km = cleaned.get("end_km")
        if start_km is not None and end_km is not None:
            if end_km <= start_km:
                raise forms.ValidationError("End KM must be greater than Start KM.")
            cleaned["km"] = end_km - start_km
        return cleaned

    def clean_from_location(self):
        return (self.cleaned_data.get("from_location") or "").strip()

    def clean_to_location(self):
        return (self.cleaned_data.get("to_location") or "").strip()

    def clean_trip_date(self):
        trip_date = self.cleaned_data["trip_date"]
        if trip_date > timezone.localdate():
            raise forms.ValidationError("A trip can't be dated in the future.")
        return trip_date

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class OrderHeaderForm(forms.ModelForm):
    """Just the header fields of a quotation — items ride in as JSON and are
    validated by the view. `created_by` is set by the view.

    A quotation may be addressed to either an existing Customer FK or a
    free-text `customer_name` (walk-in). The view enforces exactly one of
    those; this form does not, because the two are set from separate UI
    controls that the JS keeps in step.
    """

    class Meta:
        model = Order
        fields = [
            "customer", "customer_name",
            "order_date", "valid_until",
            "notes",
            "delivery_charge", "discount_amount", "discount_reason",
            "edit_reason",
        ]
        widgets = {
            "customer": forms.Select(attrs={"class": SELECT_CLASSES}),
            "customer_name": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Walk-in name"}
            ),
            "order_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "valid_until": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "notes": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
            "delivery_charge": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}
            ),
            "discount_amount": forms.NumberInput(
                attrs={"class": INPUT_CLASSES, "step": "0.01", "min": "0", "placeholder": "0.00"}
            ),
            "discount_reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "maxlength": 255, "placeholder": "Why?"}
            ),
            "edit_reason": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Why this correction?", "maxlength": 500}
            ),
        }

    def __init__(self, *args, require_edit_reason=False, **kwargs):
        super().__init__(*args, **kwargs)
        if not require_edit_reason:
            self.fields.pop("edit_reason", None)
        # Any active party may be quoted — including suppliers (who may buy
        # too) — mirroring _billable_customers.
        active = Customer.objects.filter(is_active=True, is_walk_in_account=False)
        if self.instance and self.instance.pk and self.instance.customer_id:
            active = Customer.objects.filter(
                Q(is_active=True, is_walk_in_account=False)
                | Q(pk=self.instance.customer_id)
            )
        self.fields["customer"].queryset = active
        self.fields["customer"].required = False
        if not self.initial.get("order_date") and not self.instance.pk:
            self.initial["order_date"] = timezone.localdate()

    def clean_delivery_charge(self):
        value = self.cleaned_data.get("delivery_charge") or Decimal("0")
        if value < 0:
            raise forms.ValidationError("Delivery charge cannot be negative.")
        return value

    def clean_discount_amount(self):
        value = self.cleaned_data.get("discount_amount") or Decimal("0")
        if value < 0:
            raise forms.ValidationError("Discount cannot be negative.")
        return value

    def clean_edit_reason(self):
        reason = (self.cleaned_data.get("edit_reason") or "").strip()
        if "edit_reason" in self.fields and not reason:
            raise forms.ValidationError("Give a reason for this edit.")
        return reason

    def clean(self):
        cleaned = super().clean()
        customer = cleaned.get("customer")
        walk_in_name = (cleaned.get("customer_name") or "").strip()

        # Exactly one of them must be set. Two would be ambiguous (who is
        # this quotation actually for?), zero would leave the PDF without an
        # addressee.
        if customer and walk_in_name:
            raise forms.ValidationError(
                "Pick either an existing customer or enter a walk-in name — not both."
            )
        if not customer and not walk_in_name:
            raise forms.ValidationError(
                "Pick a customer or enter a walk-in name."
            )

        if cleaned.get("discount_amount") and cleaned.get("discount_amount") > 0:
            if not (cleaned.get("discount_reason") or "").strip():
                self.add_error(
                    "discount_reason", "Give a reason for the discount."
                )

        return cleaned

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class StockAdjustmentForm(forms.ModelForm):
    """One manual stock correction for a product.

    `qty` is the *target* stock value the operator wants on the shelf.
    The view computes the signed delta (target − current) and stores it
    back into `entry.qty` before saving, so the ledger and delete-reversal
    logic continue to work on the delta. `product` and `adjusted_by` are
    set by the view.
    """

    class Meta:
        model = StockAdjustment
        fields = ["adjustment_date", "qty", "reason"]
        labels = {
            "adjustment_date": "Adjustment date",
            "qty": "New stock quantity",
            "reason": "Reason",
        }
        widgets = {
            "adjustment_date": forms.DateInput(
                format="%Y-%m-%d",
                attrs={"class": INPUT_CLASSES, "type": "date"},
            ),
            "qty": forms.NumberInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "step": "0.001",
                    "placeholder": "Enter the exact stock quantity to set (e.g. 500 or -500)",
                }
            ),
            "reason": forms.TextInput(
                attrs={
                    "class": INPUT_CLASSES,
                    "placeholder": "e.g. Physical count found 500 units on shelf",
                    "maxlength": 500,
                }
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if not self.initial.get("adjustment_date") and not self.instance.pk:
            self.initial["adjustment_date"] = timezone.localdate()

    def clean_qty(self):
        qty = self.cleaned_data.get("qty")
        if qty is None:
            raise forms.ValidationError("Enter a quantity.")
        return qty

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Give a reason for this adjustment.")
        return reason

    def clean_adjustment_date(self):
        d = self.cleaned_data["adjustment_date"]
        if d > timezone.localdate():
            raise forms.ValidationError("Adjustment can't be dated in the future.")
        return d

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class MachineForm(forms.ModelForm):
    class Meta:
        model = Machine
        fields = ["name", "is_active", "notes"]
        widgets = {
            "name": forms.TextInput(attrs={"class": INPUT_CLASSES, "placeholder": "e.g. Blowing Machine 1"}),
            "notes": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 2}),
            "is_active": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Name is required.")
        return name

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class DailyOtherWorkForm(forms.ModelForm):
    class Meta:
        model = DailyOtherWork
        fields = ["driver", "material_supply", "material_mixing", "other"]
        widgets = {
            "driver": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Who drove today, where to"}
            ),
            "material_supply": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Who supplied material to which machine"}
            ),
            "material_mixing": forms.TextInput(
                attrs={"class": INPUT_CLASSES, "placeholder": "Who mixed which material"}
            ),
            "other": forms.Textarea(
                attrs={"class": INPUT_CLASSES, "rows": 3, "placeholder": "Anything else worth logging"}
            ),
        }

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class SetUserPasswordForm(forms.Form):
    """A super admin sets any user's password by typing it in.

    Replaces the older generate-and-show flow: an operator who has to write
    the generated password down and hand it over would rather pick one
    themselves. Two fields, matched, minimum eight characters — same shape
    Django's own AdminPasswordChangeForm uses.
    """

    new_password1 = forms.CharField(
        label="New password",
        min_length=8,
        widget=forms.PasswordInput(
            attrs={"class": INPUT_CLASSES, "autocomplete": "new-password"}
        ),
        error_messages={
            "required": "Enter a new password.",
            "min_length": "Password must be at least 8 characters.",
        },
    )
    new_password2 = forms.CharField(
        label="Confirm new password",
        widget=forms.PasswordInput(
            attrs={"class": INPUT_CLASSES, "autocomplete": "new-password"}
        ),
        error_messages={"required": "Confirm the new password."},
    )

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get("new_password1")
        p2 = cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "The two passwords don't match.")
        return cleaned

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class ProfilePasswordForm(forms.Form):
    """A user changes their own password.

    Requires the current password — the audit fence against someone typing
    on an unattended session. Uses `user.check_password` to verify, same as
    Django's admin.
    """

    current_password = forms.CharField(
        label="Current password",
        widget=forms.PasswordInput(
            attrs={"class": INPUT_CLASSES, "autocomplete": "current-password"}
        ),
        error_messages={"required": "Enter your current password."},
    )
    new_password1 = forms.CharField(
        label="New password",
        min_length=8,
        widget=forms.PasswordInput(
            attrs={"class": INPUT_CLASSES, "autocomplete": "new-password"}
        ),
        error_messages={
            "required": "Enter a new password.",
            "min_length": "Password must be at least 8 characters.",
        },
    )
    new_password2 = forms.CharField(
        label="Confirm new password",
        widget=forms.PasswordInput(
            attrs={"class": INPUT_CLASSES, "autocomplete": "new-password"}
        ),
        error_messages={"required": "Confirm the new password."},
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean_current_password(self):
        pw = self.cleaned_data.get("current_password")
        if self.user is not None and not self.user.check_password(pw):
            raise forms.ValidationError("Current password is wrong.")
        return pw

    def clean(self):
        cleaned = super().clean()
        p1 = cleaned.get("new_password1")
        p2 = cleaned.get("new_password2")
        if p1 and p2 and p1 != p2:
            self.add_error("new_password2", "The two passwords don't match.")
        # Reject a "new" password that matches the old one — nothing changed,
        # but the audit says the account rotated.
        current = cleaned.get("current_password")
        if p1 and current and p1 == current:
            self.add_error("new_password1", "New password must be different from the current one.")
        return cleaned

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class ProfileDetailsForm(forms.ModelForm):
    """A user edits their own basic details (name + email). Username stays
    unchanged — it identifies the account and every record already written
    points at it, so renaming it would rewrite history."""

    class Meta:
        model = User
        fields = ["first_name", "last_name", "email"]
        widgets = {
            "first_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "last_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "email": forms.EmailInput(attrs={"class": INPUT_CLASSES}),
        }

    def first_error(self):
        for messages in self.errors.values():
            return messages[0] if messages else "Could not save."
        return "Could not save."


class BillingSettingsForm(forms.ModelForm):
    """Company-wide bill header/footer settings.

    Every field is optional except `company_name` — the print template silently
    drops any block whose fields are all blank, so a barebones setup shows just
    the name and the items, while a fully-filled setup gets the address, phone,
    bank block and terms line printed too.
    """

    class Meta:
        model = BillingSettings
        exclude = ["updated_at"]
        widgets = {
            "company_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "tagline": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "address": forms.Textarea(attrs={"class": INPUT_CLASSES, "rows": 3}),
            "phone": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "phone_alt": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "email": forms.EmailInput(attrs={"class": INPUT_CLASSES}),
            "website": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "business_reg_no": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "tax_id": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "bank_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "bank_branch": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "bank_account_name": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "bank_account_no": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "footer_note": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "terms_line": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "watermark_text": forms.TextInput(attrs={"class": INPUT_CLASSES}),
            "show_watermark": forms.CheckboxInput(attrs={"class": CHECKBOX_CLASSES}),
        }
