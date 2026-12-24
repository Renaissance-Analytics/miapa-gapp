"""Customers and invoices: what customers owe the business.

Recording an invoice posts its total to a receivable account and each line to its income account; voiding an
unpaid invoice reverses that entry. Each is one approval through the ordinary journal path, so period locks,
numbering and the integrity check apply unchanged.

A line's amount is its quantity times its unit price, rounded half up to the cent, computed here and shown on the
approval card. An invoice number is never used twice in a book, even after the invoice is voided, so a number
always points to one document. Only a name is kept for a customer.

A receipt is money a customer paid, applied in full to one or more of their open invoices (cash against the
receivable). An invoice is paid when nothing is left owed on it. Cancelling a receipt reverses its entry and its
invoices are owed again; an invoice with money applied to it cannot be voided until that money is.
"""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
import re
import uuid

from django.db import transaction
from django.db.models import Sum

from .bills import _account, _open_date, _owner
from .claims import _post
from .models import Customer, Invoice, JournalLine, Receipt, ReceiptApplication
from .services import day, fields, guarded, money, owned, require, reverse_journal, text, units

MAX_CUSTOMERS = 500
MAX_LINES = 50
MAX_OPEN = 1000
MAX_APPLIED = 50
LOOK_ALIKE_DAYS = 10
AGES = ((0, 'not_due'), (30, 'days_1_30'), (60, 'days_31_60'), (90, 'days_61_90'), (None, 'over_90'))


def _key(name):
    return ' '.join(name.split()).casefold()


def _number_key(number):
    return re.sub(r'[^0-9a-z]', '', number.casefold())


def add_check(book, value):
    fields(value, ('name',))
    name = text(value['name'], 200)
    require(_key(name) not in {_key(existing) for existing in book.customers.values_list('name', flat=True)}, 'customer_exists')
    require(book.customers.count() < MAX_CUSTOMERS, 'customer_limit')
    return name


@guarded
@transaction.atomic
def add(user, book_id, value):
    user, book = _owner(user, book_id)
    row = Customer.objects.create(book=book, name=add_check(book, value), created_by=user)
    return {'customer_id': str(row.pk)}


def _customer(book, customer_id):
    try:
        wanted = uuid.UUID(customer_id) if type(customer_id) is str else None
    except ValueError:
        wanted = None
    row = book.customers.filter(pk=wanted).first() if wanted else None
    require(row is not None and str(wanted) == customer_id, 'customer_not_found')
    return row


def line_amount(quantity, unit_price):
    """Quantity times unit price in ten-thousandths, rounded half up to the cent."""
    exact = Decimal(quantity) * Decimal(unit_price) / Decimal(10000)
    return int((exact / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)) * 100


def record_check(book, value):
    """An invoice to a customer with a number not used before in the book, priced line by line to income accounts. Read-only."""
    fields(value, ('customer_id', 'number', 'invoice_date', 'due_date', 'lines', 'receivable_account_id'))
    customer = _customer(book, value['customer_id'])
    number = text(value['number'], 40)
    require(_number_key(number) != '', 'invoice_number_invalid')
    invoice_date, due_date = day(value['invoice_date']), day(value['due_date'])
    require(due_date >= invoice_date, 'invoice_due_before_date')
    _open_date(book, invoice_date)
    receivable = _account(book, value['receivable_account_id'])
    require(receivable.category == 'asset' and not receivable.cash, 'invoice_receivable_invalid')
    require(type(value['lines']) is list and 1 <= len(value['lines']) <= MAX_LINES)
    lines = []
    for line in value['lines']:
        fields(line, ('description', 'quantity', 'unit_price', 'account_id'))
        quantity, price = units(line['quantity']), units(line['unit_price'])
        require(quantity > 0 and price > 0)
        amount = line_amount(quantity, price)
        require(amount > 0, 'invoice_line_zero')
        account = _account(book, line['account_id'])
        require(account.category == 'income', 'invoice_account_invalid')
        lines.append({'description': text(line['description'], 200), 'quantity': quantity, 'unit_price': price, 'amount': amount, 'account': account})
    require(_number_key(number) not in {_number_key(row) for row in book.invoices.values_list('number', flat=True)}, 'invoice_duplicate_number')
    require(book.invoices.filter(state='open').count() < MAX_OPEN, 'invoice_limit')
    return {'customer': customer, 'number': number, 'invoice_date': invoice_date, 'due_date': due_date, 'receivable': receivable,
            'lines': lines, 'total': sum(line['amount'] for line in lines)}


def describe(book, value):
    checked = record_check(book, value)
    return {'books': book.entity.name, 'currency': book.currency, 'customer': checked['customer'].name, 'number': checked['number'],
            'invoice_date': checked['invoice_date'].isoformat(), 'due_date': checked['due_date'].isoformat(), 'total': money(checked['total']),
            'receivable': f"{checked['receivable'].code} {checked['receivable'].name}", 'current': True,
            'lines': [{'description': line['description'], 'quantity': money(line['quantity']), 'unit_price': money(line['unit_price']),
                       'amount': money(line['amount']), 'account': f"{line['account'].code} {line['account'].name}"} for line in checked['lines']]}


@guarded
@transaction.atomic
def record(user, book_id, value):
    user, book = _owner(user, book_id)
    checked = record_check(book, value)
    entry = [{'account_id': str(checked['receivable'].pk), 'debit': money(checked['total']), 'credit': '0'}]
    entry += [{'account_id': str(line['account'].pk), 'debit': '0', 'credit': money(line['amount'])} for line in checked['lines']]
    journal = _post(user, book, 'invoice', checked['invoice_date'], f"Invoice {checked['number']} to {checked['customer'].name}"[:500],
                    f"Invoice {checked['number']} to {checked['customer'].name}, due {checked['due_date'].isoformat()}", entry)
    row = Invoice.objects.create(book=book, customer=checked['customer'], number=checked['number'], invoice_date=checked['invoice_date'],
        due_date=checked['due_date'], total_units=checked['total'], receivable_account=checked['receivable'], journal_id=journal, created_by=user,
        lines=[{'description': line['description'], 'quantity': money(line['quantity']), 'unit_price': money(line['unit_price']),
                'amount': money(line['amount']), 'account_id': str(line['account'].pk)} for line in checked['lines']])
    return {'invoice_id': str(row.pk), 'journal_id': journal}


def _invoice(book, invoice_id):
    try:
        wanted = uuid.UUID(invoice_id) if type(invoice_id) is str else None
    except ValueError:
        wanted = None
    row = book.invoices.select_related('customer').filter(pk=wanted).first() if wanted else None
    require(row is not None and str(wanted) == invoice_id, 'invoice_not_found')
    return row


def _received(book):
    """What has been received against each invoice, leaving out cancelled receipts."""
    return dict(ReceiptApplication.objects.filter(receipt__book=book, receipt__state='posted').values_list('invoice').annotate(Sum('units')))


def void_check(book, value):
    fields(value, ('invoice_id', 'date'))
    row, when = _invoice(book, value['invoice_id']), day(value['date'])
    require(row.state == 'open', 'invoice_not_open')
    require(_received(book).get(row.pk, 0) == 0, 'invoice_has_receipts')
    _open_date(book, when)
    require(when >= row.invoice_date, 'invoice_void_before_invoice')
    return row, when


def describe_void(book, value):
    row, when = void_check(book, value)
    return {'books': book.entity.name, 'currency': book.currency, 'customer': row.customer.name, 'number': row.number, 'total': money(row.total_units),
            'invoice_date': row.invoice_date.isoformat(), 'date': when.isoformat(), 'current': True}


@guarded
@transaction.atomic
def void(user, book_id, value):
    user, book = _owner(user, book_id)
    row, when = void_check(book, value)
    undone = reverse_journal(user, book_id, str(row.journal_id), {'expected_revision': book.revision, 'date': when.isoformat()})
    row.state, row.void_journal_id = 'void', undone['journal_id']
    row.save(update_fields=('state', 'void_journal'))
    return {'invoice_id': str(row.pk), 'journal_id': undone['journal_id']}


def receipt_check(book, value):
    """Money from one customer, applied in full to their open invoices and never beyond what each still owes. Read-only."""
    fields(value, ('customer_id', 'date', 'amount', 'cash_account_id', 'applied'))
    customer, when, amount = _customer(book, value['customer_id']), day(value['date']), units(value['amount'])
    require(amount > 0 and amount % 100 == 0, 'receipt_amount_invalid')
    cash = _account(book, value['cash_account_id'])
    require(cash.cash, 'receipt_cash_account_invalid')
    _open_date(book, when)
    require(type(value['applied']) is list and 1 <= len(value['applied']) <= MAX_APPLIED)
    received, applied = _received(book), []
    for part in value['applied']:
        fields(part, ('invoice_id', 'amount'))
        row, share = _invoice(book, part['invoice_id']), units(part['amount'])
        require(row.customer_id == customer.pk, 'receipt_other_customer')
        require(row.state == 'open', 'invoice_not_open')
        require(row.pk not in {line['invoice'].pk for line in applied}, 'receipt_invoice_repeated')
        require(share > 0 and share % 100 == 0, 'receipt_amount_invalid')
        owed = row.total_units - received.get(row.pk, 0)
        require(share <= owed, 'receipt_over_invoice')
        require(when >= row.invoice_date, 'receipt_before_invoice')
        applied.append({'invoice': row, 'units': share, 'owed': owed})
    require(sum(line['units'] for line in applied) == amount, 'receipt_not_fully_applied')
    near = customer.receipts.filter(state='posted', amount_units=amount, received_on__range=(when - timedelta(days=LOOK_ALIKE_DAYS), when + timedelta(days=LOOK_ALIKE_DAYS)))
    return {'customer': customer, 'date': when, 'amount': amount, 'cash': cash, 'applied': applied, 'alike': list(near.order_by('received_on', 'created_at'))}


def _numbers(receipt):
    return [(line.invoice.number, line.units) for line in receipt.applications.select_related('invoice').order_by('invoice__due_date', 'invoice__number')]


def describe_receipt(book, value):
    checked = receipt_check(book, value)
    return {'books': book.entity.name, 'currency': book.currency, 'customer': checked['customer'].name, 'date': checked['date'].isoformat(), 'amount': money(checked['amount']),
            'cash_account': f"{checked['cash'].code} {checked['cash'].name}", 'current': True,
            'invoices': [{'number': line['invoice'].number, 'due_date': line['invoice'].due_date.isoformat(), 'owed': money(line['owed']), 'applied': money(line['units']),
                          'left': money(line['owed'] - line['units'])} for line in checked['applied']],
            'possible_duplicates': [{'date': row.received_on.isoformat(), 'amount': money(row.amount_units), 'invoices': ', '.join(number for number, _ in _numbers(row))}
                                    for row in checked['alike']]}


@guarded
@transaction.atomic
def receive(user, book_id, value):
    user, book = _owner(user, book_id)
    checked = receipt_check(book, value)
    entry = [{'account_id': str(checked['cash'].pk), 'debit': money(checked['amount']), 'credit': '0'}]
    entry += [{'account_id': str(line['invoice'].receivable_account_id), 'debit': '0', 'credit': money(line['units'])} for line in checked['applied']]
    journal = _post(user, book, 'receipt', checked['date'], f"Payment from {checked['customer'].name}"[:500],
                    f"Payment from {checked['customer'].name} for {', '.join(line['invoice'].number for line in checked['applied'][:5])}"
                    + (f" and {len(checked['applied']) - 5} more" if len(checked['applied']) > 5 else ''), entry)
    row = Receipt.objects.create(book=book, customer=checked['customer'], received_on=checked['date'], amount_units=checked['amount'], cash_account=checked['cash'],
                                 journal_id=journal, created_by=user)
    for line in checked['applied']:
        ReceiptApplication.objects.create(receipt=row, invoice=line['invoice'], units=line['units'])
        if line['units'] == line['owed']:
            line['invoice'].state = 'paid'
            line['invoice'].save(update_fields=('state',))
    return {'receipt_id': str(row.pk), 'journal_id': journal}


def receipt_void_check(book, value):
    fields(value, ('receipt_id', 'date'))
    try:
        wanted = uuid.UUID(value['receipt_id']) if type(value['receipt_id']) is str else None
    except ValueError:
        wanted = None
    row = book.receipts.select_related('customer').filter(pk=wanted).first() if wanted else None
    require(row is not None and str(wanted) == value['receipt_id'], 'receipt_not_found')
    when = day(value['date'])
    require(row.state == 'posted', 'receipt_not_posted')
    _open_date(book, when)
    require(when >= row.received_on, 'receipt_void_before_receipt')
    return row, when


def describe_receipt_void(book, value):
    row, when = receipt_void_check(book, value)
    return {'books': book.entity.name, 'currency': book.currency, 'customer': row.customer.name, 'received': row.received_on.isoformat(), 'amount': money(row.amount_units),
            'date': when.isoformat(), 'invoices': [{'number': number, 'amount': money(share)} for number, share in _numbers(row)], 'current': True}


@guarded
@transaction.atomic
def receipt_void(user, book_id, value):
    user, book = _owner(user, book_id)
    row, when = receipt_void_check(book, value)
    undone = reverse_journal(user, book_id, str(row.journal_id), {'expected_revision': book.revision, 'date': when.isoformat()})
    row.state, row.void_journal_id = 'void', undone['journal_id']
    row.save(update_fields=('state', 'void_journal'))
    Invoice.objects.filter(applications__receipt=row, state='paid').update(state='open')
    return {'receipt_id': str(row.pk), 'journal_id': undone['journal_id']}


def next_number(numbers):
    """The number after the most recent one that ends in digits, keeping its prefix and width; None when there is none."""
    for number in numbers:
        found = re.fullmatch(r'(.*?)([0-9]+)', number)
        if found:
            return found.group(1) + str(int(found.group(2)) + 1).zfill(len(found.group(2)))
    return None


def _age(days):
    return next(name for limit, name in AGES if limit is None or days <= limit)


@guarded
@transaction.atomic
def receivables(user, book_id, value):
    """Customers, what each still owes as of a date with its age, and recent receipts, beside the ledger balance of the receivable accounts. Read-only."""
    _, book = owned(user, book_id)
    fields(value, ('as_of',))
    as_of = day(value['as_of'])
    rows = list(book.invoices.select_related('customer').order_by('due_date', 'invoice_date', 'number'))
    received = _received(book)
    unpaid = sorted((row for row in rows if row.state == 'open'), key=lambda row: (row.due_date >= as_of, row.due_date, row.number))
    owed = {row.pk: row.total_units - received.get(row.pk, 0) for row in unpaid}
    days = {row.pk: max((as_of - row.due_date).days, 0) for row in unpaid}
    aging, people = {name: 0 for _, name in AGES}, {}
    for row in unpaid:
        aging[_age(days[row.pk])] += owed[row.pk]
        person = people.setdefault(row.customer_id, {'customer': row.customer.name, 'owed': 0, 'overdue': 0, 'oldest_days_overdue': 0, 'invoices': 0})
        person['owed'] += owed[row.pk]
        person['overdue'] += owed[row.pk] if days[row.pk] else 0
        person['oldest_days_overdue'] = max(person['oldest_days_overdue'], days[row.pk])
        person['invoices'] += 1
    accounts = {row.receivable_account_id for row in rows}
    ledger_balance = sum(line.debit_units - line.credit_units for line in JournalLine.objects.filter(account_id__in=accounts, journal__book=book, journal__state='posted'))
    open_total = sum(owed.values())
    newest = [row.number for row in sorted(rows, key=lambda row: row.created_at, reverse=True)]
    settled = sorted((row for row in rows if row.state != 'open'), key=lambda row: row.created_at, reverse=True)[:10]
    return {'book_id': str(book.pk), 'currency': book.currency, 'as_of': as_of.isoformat(),
            'customers': [{'id': str(row.pk), 'name': row.name} for row in book.customers.order_by('name')],
            'invoices': [{'id': str(row.pk), 'customer': row.customer.name, 'number': row.number, 'invoice_date': row.invoice_date.isoformat(),
                          'due_date': row.due_date.isoformat(), 'total': money(row.total_units), 'received': money(received.get(row.pk, 0)), 'owed': money(owed[row.pk]),
                          'state': 'overdue' if days[row.pk] else 'open', 'days_overdue': days[row.pk], 'lines': len(row.lines)} for row in unpaid],
            'open_total': money(open_total), 'overdue_total': money(sum(amount for pk, amount in owed.items() if days[pk])),
            'aging': {name: money(amount) for name, amount in aging.items()},
            # Who to ask first: the most overdue money, then the most owed.
            'by_customer': [{**person, 'owed': money(person['owed']), 'overdue': money(person['overdue'])}
                            for person in sorted(people.values(), key=lambda person: (-person['overdue'], -person['owed'], person['customer']))],
            # The two differ when something was entered on a receivable account outside an invoice or a receipt; shown, never adjusted.
            'ledger_receivable': money(ledger_balance), 'difference': money(ledger_balance - open_total),
            'next_number': next_number(newest),
            'receipts': [{'id': str(row.pk), 'customer': row.customer.name, 'date': row.received_on.isoformat(), 'amount': money(row.amount_units), 'state': row.state,
                          'journal_id': str(row.journal_id), 'applied': [{'number': number, 'amount': money(share)} for number, share in _numbers(row)]}
                         for row in book.receipts.select_related('customer').order_by('-received_on', '-created_at')[:10]],
            'recent': [{'id': str(row.pk), 'customer': row.customer.name, 'number': row.number, 'total': money(row.total_units), 'state': row.state}
                       for row in settled]}
