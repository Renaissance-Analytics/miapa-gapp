"""Customer payments: applied to invoices by approval, in part or in full, never beyond what is owed, cancellable, matchable to the bank, and aged for collections."""
import json
import uuid

from django.contrib.auth import get_user_model
from django.test import TestCase

from backend.maipa.approvals import services as approvals
from backend.maipa.approvals.models import ActionRequest
from backend.maipa.intake.models import Engagement, Entity
from backend.maipa.ledger import receivables, services as ledger
from backend.maipa.ledger.models import Invoice, Journal, Receipt
from backend.maipa.workspace.models import Installation, Membership
from tests import test_bookkeeping_posting

PERIOD = {'currency': 'USD', 'period_start': '2026-01-01', 'period_end': '2026-12-31'}


class ReceiptTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        install = Installation.objects.create()
        cls.user = get_user_model().objects.create_user(username='receipt-owner')
        cls.other = get_user_model().objects.create_user(username='receipt-other')
        Membership.objects.create(user=cls.user, installation=install, role='preparer')
        Membership.objects.create(user=cls.other, installation=install, role='administrator')
        cls.entity = Entity.objects.create(engagement=Engagement.objects.create(
            owner=cls.user, installation=install, name='Synthetic receipts'), name='Synthetic receipt business')

    def setUp(self):
        self.book = ledger.create_book(self.user, self.entity.pk, PERIOD)
        self.accounts = {a['code']: a['id'] for a in self.book['accounts']}
        self.harbor = receivables.add(self.user, self.book['id'], {'name': 'Synthetic Harbor Labs'})['customer_id']
        self.orchard = receivables.add(self.user, self.book['id'], {'name': 'Synthetic Orchard Co'})['customer_id']

    def revision(self):
        return ledger.read_book(self.user, self.book['id'])['revision']

    def request(self, operation, payload, user=None):
        return approvals.request_action(user or self.user, {'operation': operation, 'summary': 'Synthetic receipt change', 'payload': {'book_id': self.book['id'], **payload}})

    def approve(self, item):
        return approvals.decide(self.user, item['id'], {'decision': 'approve', 'payload_hash': item['payload_hash']})

    def invoice(self, number, amount, customer=None, dated='2026-03-02', due='2026-04-01'):
        return receivables.record(self.user, self.book['id'], {'customer_id': customer or self.harbor, 'number': number, 'invoice_date': dated, 'due_date': due,
            'lines': [{'description': 'Design work', 'quantity': '1', 'unit_price': amount, 'account_id': self.accounts['4000']}],
            'receivable_account_id': self.accounts['1100']})['invoice_id']

    def receipt(self, amount, applied, user=None, **changes):
        return self.request('receipt.record', {'customer_id': self.harbor, 'date': '2026-03-20', 'amount': amount, 'cash_account_id': self.accounts['1000'],
            'applied': [{'invoice_id': invoice, 'amount': part} for invoice, part in applied], **changes}, user)

    def received(self, *args, **changes):
        done = self.approve(self.receipt(*args, **changes))
        self.assertEqual(done['state'], 'approved', done)
        return done['result']['receipt_id']

    def listed(self, as_of='2026-03-21', user=None):
        return receivables.receivables(user or self.user, self.book['id'], {'as_of': as_of})

    def test_one_payment_settles_an_invoice_and_part_of_another_and_the_rest_stays_owed(self):
        first, second = self.invoice('INV-1', '300', due='2026-03-10'), self.invoice('INV-2', '1000.50')
        item = self.receipt('700', [(first, '300'), (second, '400')])
        self.assertEqual(item['detail'], {'books': 'Synthetic receipt business', 'currency': 'USD', 'customer': 'Synthetic Harbor Labs', 'date': '2026-03-20',
            'amount': '700.0000', 'cash_account': '1000 Checking', 'possible_duplicates': [], 'current': True, 'invoices': [
                {'number': 'INV-1', 'due_date': '2026-03-10', 'owed': '300.0000', 'applied': '300.0000', 'left': '0.0000'},
                {'number': 'INV-2', 'due_date': '2026-04-01', 'owed': '1000.5000', 'applied': '400.0000', 'left': '600.5000'}]})
        self.assertEqual((Receipt.objects.count(), Journal.objects.count()), (0, 2))
        done = self.approve(item)
        self.assertEqual(done['state'], 'approved', done)
        row = Receipt.objects.get(pk=done['result']['receipt_id'])
        self.assertEqual((row.state, row.journal.state, row.journal.source_kind, row.journal.date.isoformat()), ('posted', 'posted', 'receipt', '2026-03-20'))
        self.assertEqual([(l.account.code, l.debit_units, l.credit_units) for l in row.journal.lines.order_by('position')],
                         [('1000', 7000000, 0), ('1100', 0, 3000000), ('1100', 0, 4000000)])
        listed = self.listed()
        self.assertEqual([(i['number'], i['total'], i['received'], i['owed']) for i in listed['invoices']], [('INV-2', '1000.5000', '400.0000', '600.5000')])
        self.assertEqual((listed['open_total'], listed['overdue_total'], listed['ledger_receivable'], listed['difference']), ('600.5000', '0.0000', '600.5000', '0.0000'))
        self.assertEqual([(i['number'], i['state']) for i in listed['recent']], [('INV-1', 'paid')])
        self.assertEqual(listed['receipts'], [{'id': str(row.pk), 'customer': 'Synthetic Harbor Labs', 'date': '2026-03-20', 'amount': '700.0000', 'state': 'posted',
            'journal_id': str(row.journal_id), 'applied': [{'number': 'INV-1', 'amount': '300.0000'}, {'number': 'INV-2', 'amount': '400.0000'}]}])
        # The income was earned when invoiced; the payment only moves it from owed to cash.
        self.assertEqual(ledger.financial_report(self.user, self.book['id'], {'from': '2026-01-01', 'to': '2026-03-31'})['income_statement']['total_income'], '1300.5000')
        self.assertEqual(ledger.verify_book(self.user, self.book['id'])['findings'], [])
        self.assertEqual((self.approve(item)['result'], Receipt.objects.count()), (done['result'], 1))      # Approving again changes nothing.
        self.received('600.50', [(second, '600.50')], date='2026-03-21')
        self.assertEqual((Invoice.objects.get(pk=second).state, self.listed()['open_total']), ('paid', '0.0000'))

    def test_a_cancelled_payment_makes_its_invoices_owed_again_and_a_part_paid_invoice_cannot_be_cancelled(self):
        first, second = self.invoice('INV-1', '300'), self.invoice('INV-2', '500')
        kept = self.received('100', [(second, '100')])
        bounced = self.received('500', [(first, '300'), (second, '200')], date='2026-03-22')
        with self.assertRaises(approvals.ApprovalError) as refused:
            self.request('invoice.void', {'invoice_id': second, 'date': '2026-03-25'})
        self.assertEqual(refused.exception.code, 'invoice_has_receipts')
        with self.assertRaises(approvals.ApprovalError) as refused:
            self.request('receipt.void', {'receipt_id': bounced, 'date': '2026-03-21'})
        self.assertEqual(refused.exception.code, 'receipt_void_before_receipt')
        item = self.request('receipt.void', {'receipt_id': bounced, 'date': '2026-03-25'})
        self.assertEqual(item['detail'], {'books': 'Synthetic receipt business', 'currency': 'USD', 'customer': 'Synthetic Harbor Labs', 'received': '2026-03-22',
            'amount': '500.0000', 'date': '2026-03-25', 'invoices': [{'number': 'INV-1', 'amount': '300.0000'}, {'number': 'INV-2', 'amount': '200.0000'}], 'current': True})
        self.assertEqual(self.approve(item)['state'], 'approved')
        row = Receipt.objects.get(pk=bounced)
        self.assertEqual((row.state, row.void_journal.source_kind, row.void_journal.source_reference), ('void', 'reversal', str(row.journal_id)))
        listed = self.listed('2026-03-25')
        self.assertEqual([(i['number'], i['received'], i['owed']) for i in listed['invoices']], [('INV-1', '0.0000', '300.0000'), ('INV-2', '100.0000', '400.0000')])
        self.assertEqual((listed['open_total'], listed['difference'], [(r['amount'], r['state']) for r in listed['receipts']]),
                         ('700.0000', '0.0000', [('500.0000', 'void'), ('100.0000', 'posted')]))
        with self.assertRaises(approvals.ApprovalError) as refused:
            self.request('receipt.void', {'receipt_id': bounced, 'date': '2026-03-26'})
        self.assertEqual(refused.exception.code, 'receipt_not_posted')
        # With its only payment cancelled, an invoice can be cancelled again.
        self.approve(self.request('receipt.void', {'receipt_id': kept, 'date': '2026-03-25'}))
        self.assertEqual(self.approve(self.request('invoice.void', {'invoice_id': second, 'date': '2026-03-25'}))['state'], 'approved')
        self.assertEqual(ledger.verify_book(self.user, self.book['id'])['findings'], [])

    def test_wrong_amounts_invoices_accounts_and_people_are_refused_and_nothing_is_posted(self):
        first, theirs = self.invoice('INV-1', '300'), self.invoice('INV-9', '80', customer=self.orchard)
        gone = self.invoice('INV-3', '50')
        receivables.void(self.user, self.book['id'], {'invoice_id': gone, 'date': '2026-03-03'})
        journals = Journal.objects.count()
        cases = (('301', [(first, '301')], {}, 'receipt_over_invoice'), ('300', [(first, '200')], {}, 'receipt_not_fully_applied'), ('200', [(first, '300')], {}, 'receipt_not_fully_applied'),
                 ('200', [(first, '100'), (first, '100')], {}, 'receipt_invoice_repeated'), ('80', [(theirs, '80')], {}, 'receipt_other_customer'),
                 ('50', [(gone, '50')], {}, 'invoice_not_open'), ('10', [(str(uuid.uuid4()), '10')], {}, 'invoice_not_found'), ('0', [(first, '0')], {}, None), ('10', [], {}, None),
                 ('300', [(first, '300'), (theirs, '0')], {}, None), ('10', [(first, 10)], {}, None), ('0.001', [(first, '0.001')], {}, 'receipt_amount_invalid'),
                 ('10', [(first, '10')], {'cash_account_id': self.accounts['1100']}, 'receipt_cash_account_invalid'), ('10', [(first, '10')], {'date': '2026-03-01'}, 'receipt_before_invoice'),
                 ('10', [(first, '10')], {'date': '2027-01-01'}, 'ledger_date_outside_period'), ('10', [(first, '10')], {'customer_id': str(uuid.uuid4())}, 'customer_not_found'),
                 ('10', [(first, '10')], {'force': True}, None))
        for amount, applied, changes, code in cases:
            with self.assertRaises(approvals.ApprovalError, msg=(amount, applied, changes)) as refused:
                self.receipt(amount, applied, **changes)
            if code:
                self.assertEqual(refused.exception.code, code, (amount, changes))
        with self.assertRaises(approvals.ApprovalError):
            self.receipt('10', [(first, '10')], self.other)
        self.assertEqual((ActionRequest.objects.filter(operation='receipt.record').count(), Receipt.objects.count(), Journal.objects.count()), (0, 0, journals))
        # Two payments asked for before either is approved: the second would take the invoice below zero and fails.
        one, two = self.receipt('200', [(first, '200')]), self.receipt('150', [(first, '150')])
        self.assertEqual(self.approve(one)['state'], 'approved')
        late = self.approve(two)
        self.assertEqual((late['state'], late['error'], Receipt.objects.count()), ('failed', 'receipt_over_invoice', 1))
        waiting = self.receipt('100', [(first, '100')])
        ledger.change_period(self.user, self.book['id'], {'expected_revision': self.revision(), 'action': 'close', 'through': '2026-03-31'})
        late = self.approve(waiting)
        self.assertEqual((late['state'], late['error'], Receipt.objects.count()), ('failed', 'ledger_period_closed', 1))

    def test_a_similar_payment_is_pointed_out_but_allowed(self):
        first = self.invoice('INV-1', '300')
        self.received('100', [(first, '100')])
        again = self.receipt('100', [(first, '100')], date='2026-03-28')
        self.assertEqual(again['detail']['possible_duplicates'], [{'date': '2026-03-20', 'amount': '100.0000', 'invoices': 'INV-1'}])
        self.assertEqual(self.receipt('100', [(first, '100')], date='2026-04-05')['detail']['possible_duplicates'], [])
        self.assertEqual(self.approve(again)['state'], 'approved')
        self.assertEqual(self.listed()['open_total'], '100.0000')

    def test_a_bank_statement_deposit_is_matched_to_the_payment_instead_of_booked_twice(self):
        first = self.invoice('INV-1', '300')
        self.received('300', [(first, '300')])
        ledger.import_statement(self.user, self.book['id'], {'expected_revision': self.revision(), 'filename': 'march.csv',
            'content': 'date,description,amount\n2026-03-21,DEPOSIT HARBOR,300.00\n', 'account_id': self.accounts['1000']})
        journal = str(Receipt.objects.get().journal_id)
        found = ledger.match_candidates(self.user, self.book['id'])['entries']
        self.assertEqual([(e['journal_id'], e['days_apart']) for e in found], [(journal, 1)])
        ledger.match_row(self.user, self.book['id'], {'expected_revision': self.revision(), 'row_id': found[0]['row_id'], 'journal_id': journal})
        self.assertEqual((ledger.match_candidates(self.user, self.book['id'])['entries'], Journal.objects.count()), ([], 2))

    def test_what_is_owed_is_aged_by_customer_for_collections(self):
        self.invoice('A', '10', due='2026-06-30', dated='2026-01-02')                              # Due on the day: not late.
        self.invoice('B', '20', due='2026-06-29', dated='2026-01-02')                              # 1 day late.
        self.invoice('C', '40', due='2026-05-31', dated='2026-01-02', customer=self.orchard)       # 30 days late.
        self.invoice('D', '80', due='2026-05-30', dated='2026-01-02', customer=self.orchard)       # 31 days late.
        self.invoice('E', '160', due='2026-04-01', dated='2026-01-02')                             # 90 days late.
        late = self.invoice('F', '320', due='2026-03-31', dated='2026-01-02', customer=self.orchard)  # 91 days late, partly paid.
        self.received('20', [(late, '20')], customer_id=self.orchard)
        listed = self.listed('2026-06-30')
        self.assertEqual(listed['aging'], {'not_due': '10.0000', 'days_1_30': '60.0000', 'days_31_60': '80.0000', 'days_61_90': '160.0000', 'over_90': '300.0000'})
        self.assertEqual(listed['by_customer'], [
            {'customer': 'Synthetic Orchard Co', 'owed': '420.0000', 'overdue': '420.0000', 'oldest_days_overdue': 91, 'invoices': 3},
            {'customer': 'Synthetic Harbor Labs', 'owed': '190.0000', 'overdue': '180.0000', 'oldest_days_overdue': 90, 'invoices': 3}])
        self.assertEqual((listed['open_total'], listed['overdue_total'], listed['difference']), ('610.0000', '600.0000', '0.0000'))

    def test_the_agent_tool_shows_payments_and_cannot_record_one(self):
        first = self.invoice('INV-1', '300')
        self.received('100', [(first, '100')])
        broker, _, _ = test_bookkeeping_posting.BookkeepingPostingTests.broker(self)
        tool = lambda arguments: broker.call('maipa_books_receivables', {'book_id': self.book['id'], **arguments})
        self.assertEqual(json.loads(tool({'as_of': '2026-03-21'})['content'][0]['text']), self.listed())
        self.assertTrue(tool({'as_of': '2026-03-21', 'amount': '200', 'applied': [{'invoice_id': first, 'amount': '200'}]})['isError'])
        self.assertEqual(Receipt.objects.count(), 1)
