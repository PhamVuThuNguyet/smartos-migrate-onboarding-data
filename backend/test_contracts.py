"""Contract import regression tests against SmartOS template search semantics."""

from datetime import date
import unittest
from unittest.mock import Mock

from import_api import Importer, search_text


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.templates = [{
            "id": "template-id", "name": "Hợp đồng thuê văn phòng",
            # Value stored by the backend's getSearchText, independent of the importer.
            "searchText": "hop dong thue van phong", "isActive": True,
        }]
        self.contracts = []
        self.client = Mock()
        self.client.items.side_effect = self.items
        self.client.mutate.return_value = {"id": "contract-id", "code": "HD-001"}
        self.booking = {
            "rows": [2], "building": "Building A", "name": "Nguyen Van A", "tax": None,
            "template": "Hợp đồng thuê văn phòng", "contract_no": "HD-001",
            "start": date(2027, 1, 1), "end": date(2027, 12, 31),
            "emails": [], "main": False, "cycle": ("months", 1), "currency": "VND",
            "spaces": [{"building": "Building A", "room": "Room A", "row": 2}],
        }
        self.importer = self.make_importer()

    def items(self, url, field, input_type, selection, filt):
        if field == "contractTemplates":
            return [
                item for item in self.templates
                if all(item.get(key) == value["eq"] for key, value in filt.items())
            ]
        if field == "contracts":
            return [item for item in self.contracts if item["code"] == filt["code"]["eq"]]
        raise AssertionError(f"Unexpected query: {field}")

    def make_importer(self):
        importer = Importer(self.client, {"contract": "contract"}, {})
        importer.locations["Building A"] = "location-id"
        importer.rooms["Building A", "Room A"] = {"id": "room-id"}
        importer.customers[importer.customer_key(self.booking)] = "customer-id"
        importer.find_bookings = Mock(return_value=[{"id": "booking-id"}])
        importer.invoice_elapsed_periods = Mock()
        importer.resolve_catalog = Mock()
        importer.ensure_floors_and_rooms = Mock()
        importer.ensure_customer = Mock()
        return importer

    def test_search_text_preserves_spaces_and_punctuation_like_backend(self):
        self.assertEqual(search_text("  Hợp đồng thuê văn phòng  "), "hop dong thue van phong")
        self.assertEqual(search_text("Mẫu HĐ - Văn phòng (2027)"), "mau hd - van phong (2027)")

    def test_existing_vietnamese_template_creates_contract(self):
        self.importer.ensure_contract_record(self.booking, "booking-id", self.booking["name"])
        self.client.mutate.assert_called_once()
        args = self.client.mutate.call_args.args
        self.assertEqual(args[1], "createContract")
        self.assertEqual(args[4]["contractTemplateId"], "template-id")
        self.assertEqual(args[4]["code"], "HD-001")
        self.assertEqual(args[4]["bookingId"], "booking-id")

    def test_template_lookup_ignores_case_and_caches_found_id(self):
        self.assertEqual(self.importer.template_id("HỢP ĐỒNG THUÊ VĂN PHÒNG"), "template-id")
        self.assertEqual(self.importer.template_id("HỢP ĐỒNG THUÊ VĂN PHÒNG"), "template-id")
        self.client.items.assert_called_once()

    def test_missing_or_inactive_template_is_reported_and_retried(self):
        for inactive in (False, True):
            with self.subTest(inactive=inactive):
                self.templates[0]["isActive"] = not inactive
                self.booking["template"] = "Hợp đồng thuê văn phòng" if inactive else "Mẫu chưa tồn tại"
                importer = self.make_importer()
                result = importer.run(date(2026, 12, 16), self.booking["spaces"], [self.booking])
                self.assertEqual(result["completedKeys"], [])
                self.assertEqual(importer.issues[0]["row"], 2)
                self.assertEqual(importer.issues[0]["column"], "Mẫu hợp đồng")
                self.assertEqual(importer.steps[-1]["action"], "contract")
                self.client.mutate.assert_not_called()

        self.templates[0]["isActive"] = True
        self.booking["template"] = "Hợp đồng thuê văn phòng"
        importer = self.make_importer()
        result = importer.run(date(2026, 12, 16), self.booking["spaces"], [self.booking])
        self.assertEqual(importer.issues, [])
        self.assertEqual(len(result["completedKeys"]), 1)
        self.client.mutate.assert_called_once()

    def test_existing_contract_is_reused(self):
        self.contracts = [{"id": "contract-id", "code": "HD-001"}]
        self.importer.ensure_contract_record(self.booking, "booking-id", self.booking["name"])
        self.client.mutate.assert_not_called()
        self.assertEqual(self.importer.steps[-1]["status"], "reused")

    def test_booking_without_contract_information_remains_optional(self):
        self.booking.update(template=None, contract_no=None)
        self.importer.ensure_contract_record(self.booking, "booking-id", self.booking["name"])
        self.client.items.assert_not_called()
        self.client.mutate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
