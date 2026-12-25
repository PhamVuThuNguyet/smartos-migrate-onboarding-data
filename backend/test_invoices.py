"""Tests for invoice_elapsed_periods and PaymentPeriod invoiceId synchronization."""

from datetime import date
import unittest
from unittest.mock import Mock, patch

from import_api import (
    PAYMENT_PERIOD_SELECTION,
    Importer,
    PreviewClient,
    end_of_day,
    start_of_day,
)

Q2 = (date(2025, 4, 1), date(2025, 6, 30))


def period_price(amount, months=3, span=Q2, slices=None, **resource):
    """One PaymentPeriod.prices row as PMS returns it (null fields included)."""
    start, end = start_of_day(span[0]), end_of_day(span[1])
    return {
        "unit": "MONTHS",
        "amount": amount,
        "leasedArea": None,
        "roomId": "room-1",
        "deskId": None,
        "areaAllocationId": None,
        "startTime": start,
        "endTime": end,
        "timeQuantity": slices or [{
            "unit": "MONTHS",
            "startTime": start,
            "endTime": end,
            "quantity": months,
            "unitPrice": amount,
            "daysInParentUnit": None,
        }],
        **resource,
    }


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
                if selection == PAYMENT_PERIOD_SELECTION:
                    return [
                        {
                            "id": "period-1",
                            "totalAmount": 429679250,
                            "startDate": start_of_day(date(2025, 4, 7)),
                            "endDate": start_of_day(date(2025, 6, 30)),
                            "prices": [period_price(164125, leasedArea=935, areaAllocationId="lot-1")],
                        },
                        {
                            "id": "period-2",
                            "totalAmount": 460370625,
                            "startDate": start_of_day(date(2025, 7, 1)),
                            "endDate": start_of_day(date(2025, 9, 30)),
                            "prices": [period_price(164125, leasedArea=935, areaAllocationId="lot-1")],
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
                [period_id] = payload["invoices"][0]["invoiceItems"][0]["paymentPeriodIds"]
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


class InvoiceQuantityDurationTests(InvoicePaymentPeriodSyncTests):
    """PMS SMT-7302: amount = unitPrice × quantity (m2/rooms) × duration (timeQuantity)."""

    # Only reuse the fixtures, not the inherited tests.
    test_waits_for_payment_period_invoice_id_before_creating_transaction = None
    test_wait_for_period_invoices_stops_at_timeout = None

    def items_for(self, *prices, **period):
        importer = self.make_importer(Mock())
        return importer.invoice_items_for_period(
            self.booking, {"prices": list(prices), **period}, "period-1", Q2[0],
        )

    def test_price_per_m2_uses_area_as_quantity_and_months_as_duration(self):
        [item] = self.items_for(period_price(164125, leasedArea=935.5, areaAllocationId="lot-1"))

        self.assertEqual(item["quantity"], 935.5)
        self.assertEqual(item["unitPrice"], 164125)
        self.assertEqual([part["quantity"] for part in item["timeQuantity"]], [3])
        self.assertEqual(item["unit"]["original"], "m²/month")
        self.assertEqual(item["paymentPeriodIds"], ["period-1"])
        self.assertNotIn("paymentPeriodId", item)
        self.assertEqual(
            item["metadata"]["resources"], [{"roomId": "room-1", "areaAllocationId": "lot-1"}],
        )
        self.assertNotIn("roomId", item["metadata"])
        self.assertEqual(item["metadata"]["quantityUnit"], "M2")

    def test_price_per_room_uses_room_count_as_quantity(self):
        [item] = self.items_for(
            period_price(5_000_000, roomId="room-1"),
            period_price(5_000_000, roomId="room-2"),
        )

        self.assertEqual(item["quantity"], 2)
        self.assertEqual(item["timeQuantity"][0]["quantity"], 3)
        self.assertEqual(item["metadata"]["resources"], [{"roomId": "room-1"}, {"roomId": "room-2"}])
        self.assertNotIn("quantityUnit", item["metadata"])

    def test_rooms_with_different_prices_stay_on_separate_lines(self):
        items = self.items_for(
            period_price(5_000_000, roomId="room-1"),
            period_price(7_000_000, roomId="room-2"),
        )

        self.assertEqual([(i["quantity"], i["unitPrice"]) for i in items], [(1, 5_000_000), (1, 7_000_000)])

    def test_price_per_person_counts_desks_within_each_room(self):
        items = self.items_for(
            period_price(1_000_000, roomId="room-1", deskId="desk-1"),
            period_price(1_000_000, roomId="room-1", deskId="desk-2"),
            period_price(1_000_000, roomId="room-2", deskId="desk-3"),
        )

        self.assertEqual([i["quantity"] for i in items], [2, 1])
        self.assertEqual(items[0]["metadata"]["resources"], [{"roomId": "room-1"}])
        self.assertNotIn("deskId", items[0]["metadata"])
        self.assertEqual(items[1]["metadata"]["deskId"], "desk-3")

    def test_every_line_date_is_the_period_start(self):
        [item] = self.items_for(period_price(164125, leasedArea=935, areaAllocationId="lot-1"))

        day = start_of_day(Q2[0])
        for line in (item, *item["timeQuantity"]):
            self.assertEqual((line["startTime"], line["endTime"]), (day, day))

    def test_partial_month_keeps_pms_day_slice(self):
        day = {
            "unit": "DAYS",
            "startTime": start_of_day(date(2025, 4, 7)),
            "endTime": end_of_day(date(2025, 4, 30)),
            "quantity": 24,
            "unitPrice": 5470.83,
            "daysInParentUnit": 30,
        }
        [item] = self.items_for(
            period_price(164125, slices=[day], leasedArea=935, areaAllocationId="lot-1"),
        )

        start = start_of_day(Q2[0])
        self.assertEqual(item["timeQuantity"], [{**day, "startTime": start, "endTime": start}])

    def test_period_discount_is_spread_over_lines(self):
        items = self.items_for(
            period_price(1_000_000, months=1, roomId="room-1"),
            period_price(2_000_000, months=1, roomId="room-2"),
            discountAmount=1_500_000,
        )

        self.assertEqual([i["discountAmount"] for i in items], [1_000_000, 500_000])

    def run_period(self, existing_invoices, created=None):
        payments = []

        def items(url, field, input_type, selection, filt):
            if field == "invoices":
                return existing_invoices
            return [{
                "id": "period-1",
                "invoiceId": "inv-1",
                "totalAmount": 460370625,
                "startDate": start_of_day(Q2[0]),
                "endDate": end_of_day(Q2[1]),
                "prices": [period_price(164125, leasedArea=935, areaAllocationId="lot-1")],
            }]

        def mutate(url, field, input_type, selection, payload):
            if field == "createInvoices":
                return [created]
            payments.append(payload)
            return {"id": "tx-1", "code": "TX-1"}

        client = Mock()
        client.items.side_effect = items
        client.mutate.side_effect = mutate
        importer = self.make_importer(client)
        importer.invoice_elapsed_periods(date(2025, 7, 5), self.booking, "booking-1", "WON")
        self.assertEqual(importer.issues, [])
        return importer, payments

    def test_payment_matches_invoice_total_computed_by_pms(self):
        # 460370625 × 1.1 rounds to 506407688 locally; PMS's own total wins.
        _, [payment] = self.run_period([], {"id": "inv-1", "code": "C1", "totalAmount": 506407690})

        self.assertEqual(payment["amount"], 506407690)
        self.assertEqual(payment["invoices"], [{"id": "inv-1", "amount": 506407690}])

    def test_reuses_existing_invoice_found_by_payment_period_ids(self):
        importer, payments = self.run_period([{
            "id": "inv-1", "code": "C1", "status": "CONFIRMED", "paidAmount": 0,
            "totalAmount": 506407690, "transactions": [],
            "invoiceItems": [{"paymentPeriodIds": ["period-1"]}],
        }])

        self.assertEqual([p["amount"] for p in payments], [506407690])
        self.assertEqual(importer.summary()["created"], {"transaction": 1})

    def test_missing_price_lines_is_reported(self):
        with self.assertRaisesRegex(Exception, "không có dòng giá"):
            self.items_for()

    def test_preview_client_exposes_the_same_price_lines(self):
        client = PreviewClient()
        client._bookings["b"] = {
            "startTime": start_of_day(Q2[0]),
            "endTime": end_of_day(Q2[1]),
            "paymentSettings": {"duration": 3},
            "zones": [{"zoneId": "zone-1", "lots": [
                {"name": "A", "leasedArea": 935.0, "packages": [{"id": "p", "amount": 164125.0}]},
            ]}],
        }
        [period] = client.items("", "paymentPeriods", "", PAYMENT_PERIOD_SELECTION, {"bookingId": {"eq": "b"}})
        [item] = self.items_for(*period["prices"])

        self.assertEqual((item["quantity"], item["timeQuantity"][0]["quantity"]), (935.0, 3))
        self.assertEqual(period["totalAmount"], 164125 * 935 * 3)


if __name__ == "__main__":
    unittest.main()
