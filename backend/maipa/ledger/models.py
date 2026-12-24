"""Native books, immutable financial proposals and retained source lineage."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

CATEGORIES = ('asset', 'liability', 'equity', 'income', 'expense')


class Book(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entity = models.OneToOneField('intake.Entity', on_delete=models.PROTECT)
    currency = models.CharField(max_length=3)
    period_start = models.DateField()
    period_end = models.DateField()
    # Entries dated on or before this day can no longer be proposed, posted or reversed into.
    closed_through = models.DateField(null=True, blank=True)
    revision = models.PositiveIntegerField(default=0)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(period_end__gte=models.F('period_start')),
                                               name='ledger_book_period'),
                       models.CheckConstraint(condition=models.Q(revision__lt=2_000_000_000),
                                              name='ledger_book_revision')]


class Account(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='accounts', on_delete=models.PROTECT)
    code = models.CharField(max_length=16)
    name = models.CharField(max_length=128)
    category = models.CharField(max_length=9)
    # A bank account or cash on hand. Only the person's approval changes it.
    cash = models.BooleanField(default=False)
    # Cash the person set aside (tax, deposits held for others): in the books, but not usable.
    restricted = models.BooleanField(default=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'code'), name='ledger_account_code'),
                       models.CheckConstraint(condition=models.Q(category__in=CATEGORIES), name='ledger_account_category'),
                       models.CheckConstraint(condition=models.Q(cash=False) | models.Q(category='asset'), name='ledger_account_cash_asset'),
                       models.CheckConstraint(condition=models.Q(restricted=False) | models.Q(cash=True), name='ledger_account_restricted_cash')]


class AppendOnly(models.Model):
    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('Ledger evidence is append-only')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Ledger evidence is append-only')


class Journal(AppendOnly):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='journals', on_delete=models.PROTECT)
    operation_id = models.UUIDField()
    sequence = models.PositiveIntegerField()
    request_hash = models.CharField(max_length=64)
    payload_hash = models.CharField(max_length=64)
    state = models.CharField(max_length=6, default='draft')
    date = models.DateField()
    description = models.CharField(max_length=500)
    source_kind = models.CharField(max_length=8)
    source_reference = models.CharField(max_length=256)
    evidence = models.JSONField()
    total_units = models.BigIntegerField()
    proposed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'operation_id'), name='ledger_journal_operation'),
                       models.UniqueConstraint(fields=('book', 'sequence'), name='ledger_journal_sequence'),
                       # A discarded draft keeps its record but no longer holds its source: the line or reference can get a corrected entry.
                       models.UniqueConstraint(fields=('book', 'source_kind', 'source_reference'), condition=~models.Q(state='voided'), name='ledger_journal_live_source'),
                       models.CheckConstraint(condition=models.Q(state__in=('draft', 'posted', 'voided')), name='ledger_journal_states'),
                       models.CheckConstraint(condition=models.Q(total_units__gt=0, total_units__lte=999999999999999999), name='ledger_journal_total')]


class JournalLine(AppendOnly):
    journal = models.ForeignKey(Journal, related_name='lines', on_delete=models.PROTECT)
    account = models.ForeignKey(Account, on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField()
    debit_units = models.BigIntegerField(default=0)
    credit_units = models.BigIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('journal', 'position'), name='ledger_line_position'),
                       models.CheckConstraint(condition=(models.Q(debit_units__gt=0, credit_units=0)
                           | models.Q(credit_units__gt=0, debit_units=0)), name='ledger_line_one_side')]


class LedgerEvent(AppendOnly):
    book = models.ForeignKey(Book, on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    action = models.CharField(max_length=24)
    target = models.UUIDField()
    payload_hash = models.CharField(max_length=64)
    at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'revision'), name='ledger_event_revision')]


class PostingReceipt(AppendOnly):
    journal = models.OneToOneField(Journal, primary_key=True, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    observed_revision = models.PositiveIntegerField()
    revision = models.PositiveIntegerField()
    payload_hash = models.CharField(max_length=64)
    at = models.DateTimeField(default=timezone.now)


class SourceImport(AppendOnly):
    """One uploaded statement file. The exact bytes' hash makes re-imports idempotent."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='imports', on_delete=models.PROTECT)
    sha256 = models.CharField(max_length=64)
    filename = models.CharField(max_length=128)
    row_count = models.PositiveIntegerField()
    # The bank or cash account this statement belongs to, when the importer named one.
    account = models.ForeignKey(Account, null=True, blank=True, on_delete=models.PROTECT)
    # The statement's own opening and closing balance, when given; the rows then add up from one to the other.
    opening_units = models.BigIntegerField(null=True, blank=True)
    closing_units = models.BigIntegerField(null=True, blank=True)
    imported_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'sha256'), name='ledger_import_file_once')]


class Reconciliation(AppendOnly):
    """A statement the person reviewed and recorded as agreeing with the books, with the figures as they then stood."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    statement = models.OneToOneField('SourceImport', related_name='reconciliation', on_delete=models.PROTECT)
    account = models.ForeignKey(Account, on_delete=models.PROTECT)
    as_of = models.DateField()
    closing_units = models.BigIntegerField()
    book_units = models.BigIntegerField()
    unrecorded_units = models.BigIntegerField()
    outstanding_units = models.BigIntegerField()
    figures_hash = models.CharField(max_length=64)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)


class SourceRowMatch(AppendOnly):
    """A statement line settled without an entry of its own: by an entry another line already produced (the second
    side of a transfer), or as a repeat of a line from an overlapping statement."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # A line can be settled again after the entry that settled it is reversed, so this is not one-to-one.
    row = models.ForeignKey('SourceRow', related_name='settlements', on_delete=models.PROTECT)
    journal = models.ForeignKey(Journal, null=True, blank=True, related_name='matches', on_delete=models.PROTECT)
    duplicate_of = models.ForeignKey('SourceRow', null=True, blank=True, related_name='duplicates', on_delete=models.PROTECT)
    matched_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(journal__isnull=False, duplicate_of__isnull=True)
                                              | models.Q(journal__isnull=True, duplicate_of__isnull=False), name='ledger_row_match_one_kind')]


class SourceRow(AppendOnly):
    """One statement line exactly as imported; journals cite it by ID."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    source_import = models.ForeignKey(SourceImport, related_name='rows', on_delete=models.PROTECT)
    row_number = models.PositiveIntegerField()
    date = models.DateField()
    description = models.CharField(max_length=500)
    amount_units = models.BigIntegerField()
    reference = models.CharField(max_length=128, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('source_import', 'row_number'), name='ledger_import_row_once'),
                       models.CheckConstraint(condition=~models.Q(amount_units=0), name='ledger_import_row_nonzero')]


class RecurringEntry(models.Model):
    """A template the person approved: the same balanced entry, drafted once for each month on a day. It never posts by itself."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='schedules', on_delete=models.PROTECT)
    description = models.CharField(max_length=500)
    lines = models.JSONField()
    day = models.PositiveSmallIntegerField()
    starts = models.DateField()
    ends = models.DateField(null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    stopped_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(day__gte=1, day__lte=31), name='ledger_schedule_day'),
                       models.CheckConstraint(condition=models.Q(ends__isnull=True) | models.Q(ends__gte=models.F('starts')), name='ledger_schedule_range')]


class ReportRelease(AppendOnly):
    """Statements for a closed period as the person approved releasing them. Kept exactly; later changes to the books are shown against it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='releases', on_delete=models.PROTECT)
    number = models.PositiveIntegerField()
    title = models.CharField(max_length=120)
    period_from = models.DateField()
    period_to = models.DateField()
    statements = models.JSONField()
    totals = models.JSONField()
    figures_hash = models.CharField(max_length=64)
    book_revision = models.PositiveIntegerField()
    released_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'number'), name='ledger_release_number'),
                       models.CheckConstraint(condition=models.Q(period_to__gte=models.F('period_from')), name='ledger_release_range')]


class EntityGroup(models.Model):
    """Books the person asked to read together. Grouping changes no book; removing a group only hides it."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    name = models.CharField(max_length=120)
    created_at = models.DateTimeField(default=timezone.now)
    removed_at = models.DateTimeField(null=True)


class EntityGroupBook(models.Model):
    group = models.ForeignKey(EntityGroup, related_name='members', on_delete=models.PROTECT)
    book = models.ForeignKey(Book, related_name='+', on_delete=models.PROTECT)
    position = models.PositiveSmallIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=('group', 'book'), name='ledger_group_book'),
                       models.UniqueConstraint(fields=('group', 'position'), name='ledger_group_position')]


class EntityGroupElimination(models.Model):
    """An account of a member book the person approved as holding dealings with other members of the group."""
    group = models.ForeignKey(EntityGroup, related_name='eliminations', on_delete=models.CASCADE)
    account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('group', 'account'), name='ledger_group_elimination')]


class CashPlanItem(models.Model):
    """Cash the person expects in or out but has not booked. A plan, never an entry: it reaches the forecast and nothing else."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='plan_items', on_delete=models.PROTECT)
    description = models.CharField(max_length=200)
    amount_units = models.BigIntegerField()
    date = models.DateField()
    every = models.CharField(max_length=5, null=True)
    until = models.DateField(null=True)
    scenario = models.CharField(max_length=60, null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)
    removed_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=~models.Q(amount_units=0), name='ledger_plan_amount'),
                       models.CheckConstraint(condition=models.Q(every__isnull=True) | models.Q(every__in=('week', 'month')), name='ledger_plan_every'),
                       models.CheckConstraint(condition=models.Q(until__isnull=True) | models.Q(until__gte=models.F('date')), name='ledger_plan_until')]


class BudgetLine(models.Model):
    """What the person planned to earn or spend on one account in one month. A plan, never an entry."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='budget_lines', on_delete=models.PROTECT)
    account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    month = models.DateField()
    amount_units = models.BigIntegerField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'account', 'month'), name='ledger_budget_line'),
                       # No constraint on the day of `month`: a date-part lookup compiles to a Django-only SQLite function,
                       # which a plain SQLite reader (the install backup's integrity check) cannot evaluate. The service sets day 1.
                       models.CheckConstraint(condition=models.Q(amount_units__gte=0), name='ledger_budget_amount')]


class Decision(models.Model):
    """Something the person decided and asked to look at again on a date. A note beside the books, never an entry."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='decisions', on_delete=models.PROTECT)
    title = models.CharField(max_length=200)
    note = models.CharField(max_length=1000)
    decided_on = models.DateField()
    review_on = models.DateField()
    outcome = models.CharField(max_length=1000, null=True)
    closed_on = models.DateField(null=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(closed_on__isnull=True, outcome__isnull=True) | models.Q(closed_on__isnull=False, outcome__isnull=False),
                                              name='ledger_decision_outcome')]


class Vendor(models.Model):
    """Someone the business pays."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='vendors', on_delete=models.PROTECT)
    name = models.CharField(max_length=200)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'name'), name='ledger_vendor_name')]


class VendorPayment(AppendOnly):
    """One approved version of how a vendor is paid. Versions are never edited or removed; a change adds the next one."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    vendor = models.ForeignKey(Vendor, related_name='payments', on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    method = models.CharField(max_length=16)
    details = models.CharField(max_length=500)
    verified_by = models.CharField(max_length=300)
    set_on = models.DateField()
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('vendor', 'version'), name='ledger_vendor_payment_version'),
                       models.CheckConstraint(condition=models.Q(version__gte=1), name='ledger_vendor_payment_first'),
                       models.CheckConstraint(condition=models.Q(method__in=('bank_transfer', 'check', 'card', 'cash', 'other')), name='ledger_vendor_payment_method')]


class Bill(models.Model):
    """What a vendor billed the business. Its amounts live in the journal entries it points to; this row tracks what is still owed."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='bills', on_delete=models.PROTECT)
    vendor = models.ForeignKey(Vendor, related_name='bills', on_delete=models.PROTECT)
    reference = models.CharField(max_length=100)
    description = models.CharField(max_length=200)
    bill_date = models.DateField()
    due_date = models.DateField()
    amount_units = models.BigIntegerField()
    account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    payable_account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    state = models.CharField(max_length=4, default='open')
    paid_on = models.DateField(null=True)
    journal = models.ForeignKey(Journal, related_name='+', on_delete=models.PROTECT)
    payment_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    void_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(state__in=('open', 'paid', 'void')), name='ledger_bill_state'),
                       models.CheckConstraint(condition=models.Q(amount_units__gt=0), name='ledger_bill_amount'),
                       models.CheckConstraint(condition=models.Q(due_date__gte=models.F('bill_date')), name='ledger_bill_due')]


class ExpenseClaim(models.Model):
    """Business costs someone paid personally. Its amounts live in the journal entries it points to; this row tracks what is still owed to them."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='claims', on_delete=models.PROTECT)
    claimant = models.CharField(max_length=100)
    claim_date = models.DateField()
    lines = models.JSONField()
    total_units = models.BigIntegerField()
    payable_account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    state = models.CharField(max_length=4, default='open')
    paid_on = models.DateField(null=True)
    journal = models.ForeignKey(Journal, related_name='+', on_delete=models.PROTECT)
    payment_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    void_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(state__in=('open', 'paid', 'void')), name='ledger_claim_state'),
                       models.CheckConstraint(condition=models.Q(total_units__gt=0), name='ledger_claim_total')]


class Customer(models.Model):
    """Someone the business bills. Only a name is kept."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='customers', on_delete=models.PROTECT)
    name = models.CharField(max_length=200)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('book', 'name'), name='ledger_customer_name')]


class Invoice(models.Model):
    """What the business billed a customer. Its amounts live in the journal entries it points to; this row tracks what is still to be received."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='invoices', on_delete=models.PROTECT)
    customer = models.ForeignKey(Customer, related_name='invoices', on_delete=models.PROTECT)
    number = models.CharField(max_length=40)
    invoice_date = models.DateField()
    due_date = models.DateField()
    lines = models.JSONField()
    total_units = models.BigIntegerField()
    receivable_account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    state = models.CharField(max_length=4, default='open')
    journal = models.ForeignKey(Journal, related_name='+', on_delete=models.PROTECT)
    void_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(state__in=('open', 'paid', 'void')), name='ledger_invoice_state'),
                       models.CheckConstraint(condition=models.Q(total_units__gt=0), name='ledger_invoice_total'),
                       models.CheckConstraint(condition=models.Q(due_date__gte=models.F('invoice_date')), name='ledger_invoice_due')]


class Receipt(models.Model):
    """Money a customer paid. Its amounts live in the journal entry it points to; its applications say which invoices it settled."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    book = models.ForeignKey(Book, related_name='receipts', on_delete=models.PROTECT)
    customer = models.ForeignKey(Customer, related_name='receipts', on_delete=models.PROTECT)
    received_on = models.DateField()
    amount_units = models.BigIntegerField()
    cash_account = models.ForeignKey(Account, related_name='+', on_delete=models.PROTECT)
    state = models.CharField(max_length=6, default='posted')
    journal = models.ForeignKey(Journal, related_name='+', on_delete=models.PROTECT)
    void_journal = models.ForeignKey(Journal, related_name='+', null=True, on_delete=models.PROTECT)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(state__in=('posted', 'void')), name='ledger_receipt_state'),
                       models.CheckConstraint(condition=models.Q(amount_units__gt=0), name='ledger_receipt_amount')]


class ReceiptApplication(models.Model):
    """The part of a receipt that settled an invoice."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt = models.ForeignKey(Receipt, related_name='applications', on_delete=models.PROTECT)
    invoice = models.ForeignKey(Invoice, related_name='applications', on_delete=models.PROTECT)
    units = models.BigIntegerField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=('receipt', 'invoice'), name='ledger_receipt_invoice'),
                       models.CheckConstraint(condition=models.Q(units__gt=0), name='ledger_receipt_units')]
