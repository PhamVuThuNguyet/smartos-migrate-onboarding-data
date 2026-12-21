"""Tests for invoice_elapsed_periods and PaymentPeriod invoiceId synchronization."""

from datetime import date
import unittest
from unittest.mock import Mock, patch

from import_api import Importer, start_of_day


class InvoicePaymentPeriodSyncTests(unittest.TestCase):
    def setUp(self):
        self.booking = {
            "rows": [2],
            "building": "ARTEMIS",
            "name": "CÔNG TY CP TẬP ĐOÀN WONGROUP",
            "tax": None,
            "emails": [],
            "main": False,
            "start": date(2025, 4, 7),
            "end": date(2028, 4, 6),
            "cycle": ("months", 3),
            "monthly_calc": "Calendar",
            "currency": "VND",
            "fx": None,
            "contract_no": "02/2025/HĐTMB/IMG-WON",
            "apply_tax": True,
            "is_zone": True,
            "spaces": [{
                "building": "ARTEMIS",
                "room": "Tầng 7",
                "row": 2,
                "price_type": "PER_SQUARE_METER",
                "area": 935.0,
                "rent": 164125.0,
                "lot_name": "T729-T735, T714-T716",
            }],
        }

    def make_importer(self, client):
        importer = Importer(
            client,
            {
                "property": "property",
                "customer": "customer",
                "reservation": "reservation",
                "payment": "payment",
                "contract": "contract",
            },
            {"paymentMethodId": "method-1"},
        )
        importer.locations["ARTEMIS"] = "loc-1"
        importer.rooms[("ARTEMIS", "Tầng 7")] = {"id": "zone-1"}
        importer.customers[importer.customer_key(self.booking)] = "cust-1"
        return importer

    def test_waits_for_payment_period_invoice_id_before_creating_transaction(self):
        events = []
        period_poll_count = 0

        def items(url, field, input_type, selection, filt):
            nonlocal period_poll_count
            if field == "paymentPeriods":
                period_poll_count += 1
                if selection == "id totalAmount startDate endDate":
                    return [
                        {
                            "id": "period-1",
                            "totalAmount": 429679250,
                            "startDate": start_of_day(date(2025, 4, 7)),
                            "endDate": start_of_day(date(2025, 6, 30)),
                        },
                        {
                            "id": "period-2",
                            "totalAmount": 460370625,
                            "startDate": start_of_day(date(2025, 7, 1)),
                            "endDate": start_of_day(date(2025, 9, 30)),
                        },
                    ]
                events.append(("poll_invoice_id", period_poll_count))
                # First poll: reservation service hasn't linked invoiceId yet.
                if period_poll_count == 2:
                    return [
                        {"id": "period-1", "invoiceId": "inv-1"},
                        {"id": "period-2", "invoiceId": None},
                    ]
                return [
                    {"id": "period-1", "invoiceId": "inv-1"},
                    {"id": "period-2", "invoiceId": "inv-2"},
                ]
            if field == "invoices":
                return []
            raise AssertionError(f"Unexpected query: {field}")

        def mutate(url, field, input_type, selection, payload):
            if field == "createInvoices":
                period_id = payload["invoices"][0]["invoiceItems"][0]["paymentPeriodId"]
                inv_id = "inv-1" if period_id == "period-1" else "inv-2"
                events.append(("createInvoices", period_id, inv_id))
                return [{"id": inv_id, "code": f"CODE-{inv_id}"}]
            if field == "createInvoicePaymentTransaction":
                inv_id = payload["invoices"][0]["id"]
                events.append(("createInvoicePaymentTransaction", inv_id))
                return {"id": f"tx-{inv_id}", "code": f"TX-{inv_id}"}
            raise AssertionError(f"Unexpected mutation: {field}")

        client = Mock()
        client.items.side_effect = items
        client.mutate.side_effect = mutate
        importer = self.make_importer(client)

        with patch("import_api.sleep", return_value=None) as sleep_mock:
            importer.invoice_elapsed_periods(
                date(2025, 10, 5),
                self.booking,
                "booking-1",
                self.booking["name"],
            )

        self.assertEqual(importer.issues, [])
        sleep_mock.assert_called_once()
        tx_indices = [
            idx for idx, ev in enumerate(events) if ev[0] == "createInvoicePaymentTransaction"
        ]
        last_poll_idx = max(idx for idx, ev in enumerate(events) if ev[0] == "poll_invoice_id")
        self.assertEqual(len(tx_indices), 2)
        self.assertTrue(all(idx > last_poll_idx for idx in tx_indices))

    def test_wait_for_period_invoices_stops_at_timeout(self):
        client = Mock()
        client.items.return_value = [{"id": "period-1", "invoiceId": None}]
        importer = self.make_importer(client)

        ticks = iter([0.0, 0.25, 1.0, 2.0])
        with (
            patch("import_api.monotonic", side_effect=lambda: next(ticks, 2.0)),
            patch("import_api.sleep", return_value=None),
        ):
            importer.wait_for_period_invoices("booking-1", {"period-1"}, timeout=1.5)

        self.assertGreaterEqual(client.items.call_count, 2)


if __name__ == "__main__":
    unittest.main()
