import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

from monthly_invoice import ClinicError, issue, open_database


class FakeSquare:
    location = "sandbox-location"

    def __init__(self):
        self.created = 0
        self.invoices = {}
        self.closed = {}
        self.fail_publish = False

    def create_order(self, row):
        self.created += 1
        return str(self.created)

    def create_invoice(self, row, order_id):
        invoice = {"id": order_id, "version": 1, "status": "DRAFT",
                   "public_url": f"https://example.com/{order_id}"}
        self.invoices[order_id] = invoice
        return invoice

    def invoice(self, invoice_id):
        return self.invoices[invoice_id]

    def order(self, order_id):
        return {"closed_at": self.closed.get(order_id)}

    def publish(self, row, invoice):
        if self.fail_publish:
            raise ClinicError("connection lost")
        invoice["status"] = "UNPAID"
        return invoice


class MonthlyInvoiceTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "test.sqlite3"
        self.square = FakeSquare()
        self.january = date(2027, 1, 31)
        self.february = date(2027, 2, 1)

    def issue(self, dose="2.5", day=None):
        with open_database(self.db) as connection:
            return issue(connection, self.square, "CLINIC-01", "SQUARE-01", dose, day or self.january)

    def test_retry_and_different_dose(self):
        self.assertEqual(self.issue(), self.issue())
        with self.assertRaises(ClinicError):
            self.issue("5")
        self.assertEqual(self.square.created, 1)

    def test_concurrent_calls_create_one_invoice(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            first, second = list(executor.map(lambda _: self.issue(), range(2)))
        self.assertEqual(first, second)
        self.assertEqual(self.square.created, 1)

    def test_resume_after_publish_error(self):
        self.square.fail_publish = True
        with self.assertRaises(ClinicError):
            self.issue()
        self.square.fail_publish = False
        self.assertEqual(self.issue(), "https://example.com/1")
        self.assertEqual(self.square.created, 1)

    def test_month_boundary_in_japan(self):
        self.issue()
        with self.assertRaises(ClinicError):
            self.issue(day=self.february)
        invoice = self.square.invoice("1")
        invoice["status"] = "PAID"
        self.square.closed["1"] = "2027-01-31T15:00:00Z"
        with self.assertRaises(ClinicError):
            self.issue(day=self.february)
        self.square.closed["1"] = "2027-01-31T14:59:59Z"
        self.assertEqual(self.issue(day=self.february), "https://example.com/2")


if __name__ == "__main__":
    unittest.main()
