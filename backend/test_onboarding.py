"""Regression checks for the Zone booking template and mutation payloads."""

from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

import openpyxl

from import_api import Importer, PreviewClient, preview_workbook
from onboarding import (
    COLUMNS, LABELS, build_template, duplicate_rooms, group_bookings, read_onboarding, read_row,
)


def row(**values):
    raw = dict.fromkeys(LABELS)
    raw.update(
        building="Building A", floor="Floor 1", room="Zone A",
        room_type="Zone", package_type="Price/m2", area=25.5,
        lot_name="Lot 01", service="Office", rent=100000, currency="VND",
        name="Nguyen Van A", email="customer@example.com",
        start="01/01/2027", end="31/12/2027", cycle=1, monthly_calc="Cycle",
    )
    raw.update(values)
    return raw


class OnboardingTests(unittest.TestCase):
    def booking_context(self, rows):
        spaces = []
        for index, raw in enumerate(rows, start=2):
            space, errors = read_row(index, raw)
            self.assertEqual(errors, [])
            spaces.append(space)
        bookings, errors = group_bookings(spaces)
        self.assertEqual(errors, [])
        self.assertEqual(len(bookings), 1)
        booking = bookings[0]
        client = Mock()
        importer = Importer(client, {"reservation": "reservation"}, {})
        importer.locations["Building A"] = "location-id"
        importer.customers[importer.customer_key(booking)] = "customer-id"
        ready = [(space, {"id": "existing-zone", "reused": True}) for space in spaces]
        return importer, booking, ready

    def test_downloaded_template_matches_reader(self):
        content = build_template()
        sheet = openpyxl.load_workbook(BytesIO(content)).active
        headers = [cell.value for cell in sheet[1]]
        self.assertIn("Lot name", headers)
        self.assertFalse(any("minRent" in header for header in headers))
        with TemporaryDirectory() as directory:
            path = Path(directory) / "template.xlsx"
            path.write_bytes(content)
            self.assertEqual(read_onboarding(path)["errors"], [])

    def test_lot_name_required_only_for_zone_bookings(self):
        for overrides, missing_lot in (
            ({"lot_name": None}, True),
            ({"lot_name": None, "name": None}, False),
            ({"lot_name": None, "room_type": "Room", "package_type": "Price/room"}, False),
        ):
            with self.subTest(overrides=overrides):
                _space, errors = read_row(2, row(**overrides))
                self.assertEqual(bool(errors), missing_lot)
                if missing_lot:
                    self.assertEqual(errors[0]["column"], "Lot name")

    def test_preview_uses_excel_area_and_custom_lot_names(self):
        rows = [
            row(),
            row(room="Zone B", lot_name="Lot 02", area=10),
            row(room="Room A", room_type="Room", package_type="Price/room", lot_name=None),
        ]
        workbook = openpyxl.load_workbook(BytesIO(build_template()))
        for raw in rows:
            workbook.active.append([raw[key] for key, _label in COLUMNS])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "onboarding.xlsx"
            workbook.save(path)
            preview = preview_workbook(path)
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["error"], "")
        rooms = [call["input"] for call in preview["calls"] if call["mutation"] == "createRoom"]
        self.assertEqual(len(rooms), 3)
        self.assertTrue(all(room["minRent"] == 0 for room in rooms))
        bookings = [call["input"] for call in preview["calls"] if call["mutation"] == "createBooking"]
        self.assertEqual(len(bookings), 2)
        zone = next(booking for booking in bookings if booking.get("zones"))
        self.assertEqual(zone["rentalArea"], 35.5)
        lots = [lot for zone in zone["zones"] for lot in zone["lots"]]
        self.assertEqual([lot["name"] for lot in lots], ["Lot 01", "Lot 02"])
        self.assertEqual([lot["leasedArea"] for lot in lots], [25.5, 10])
        self.assertTrue(all(lot["isDefaultName"] is False for lot in lots))
        room_booking = next(booking for booking in bookings if booking.get("rooms"))
        self.assertNotIn("rentalArea", room_booking)
        self.assertNotIn("zones", room_booking)

    def test_existing_zone_area_does_not_override_excel_rental_area(self):
        space, errors = read_row(2, row())
        self.assertEqual(errors, [])
        bookings, errors = group_bookings([space])
        self.assertEqual(errors, [])
        booking = bookings[0]
        client = PreviewClient()
        importer = Importer(client, {"reservation": "reservation"}, {})
        importer.locations["Building A"] = "location-id"
        importer.services["Office"] = "service-id"
        importer.customers[importer.customer_key(booking)] = "customer-id"
        existing_room = {
            "id": "existing-zone", "area": 999, "reused": True,
            "packages": [{"id": "package-id", "serviceId": "service-id", "unit": "MONTHS"}],
        }
        importer.create_booking(booking, [(space, existing_room)], booking["name"])
        payload = client.calls[0]["input"]
        self.assertEqual(payload["rentalArea"], 25.5)
        self.assertEqual(payload["zones"][0]["lots"][0]["leasedArea"], 25.5)

    def test_multiple_lots_share_one_zone_in_preview(self):
        workbook = openpyxl.load_workbook(BytesIO(build_template()))
        for raw in (row(area=0.1), row(lot_name="Lot 02", area=0.2)):
            workbook.active.append([raw[key] for key, _label in COLUMNS])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "multiple-lots.xlsx"
            workbook.save(path)
            preview = preview_workbook(path)
        self.assertEqual(preview["errors"], [])
        rooms = [call for call in preview["calls"] if call["mutation"] == "createRoom"]
        self.assertEqual(len(rooms), 1)
        bookings = [call["input"] for call in preview["calls"] if call["mutation"] == "createBooking"]
        self.assertEqual(len(bookings), 1)
        payload = bookings[0]
        self.assertEqual(payload["rentalType"], "AREA")
        self.assertEqual(payload["rentalArea"], 0.3)
        self.assertEqual(len(payload["zones"]), 1)
        lots = payload["zones"][0]["lots"]
        self.assertEqual([lot["name"] for lot in lots], ["Lot 01", "Lot 02"])
        self.assertEqual([lot["leasedArea"] for lot in lots], [0.1, 0.2])
        # Custom lot names do not need a default sequence or a client-generated allocation ID.
        self.assertTrue(all(lot["isDefaultName"] is False for lot in lots))
        self.assertTrue(all("defaultSequence" not in lot for lot in lots))
        self.assertTrue(all("areaAllocationId" not in lot for lot in lots))

    def test_zone_validation_matches_backend(self):
        for overrides, column in (
            ({"area": 10.001}, "Diện tích (m2)"),
            ({"area": float("inf")}, "Diện tích (m2)"),
            ({"lot_name": "a" * 256}, "Lot name"),
        ):
            with self.subTest(overrides=overrides):
                _space, errors = read_row(2, row(**overrides))
                self.assertTrue(any(error["column"] == column for error in errors))
        for area in (10, 10.5, 10.01):
            with self.subTest(area=area):
                _space, errors = read_row(2, row(area=area))
                self.assertEqual(errors, [])

    def test_overlapping_rooms_and_duplicate_lots_remain_invalid(self):
        for first, second in (
            (row(), row()),
            (
                row(room_type="Room", package_type="Price/room"),
                row(room_type="Room", package_type="Price/room", name="Another customer"),
            ),
        ):
            spaces = [read_row(index, raw)[0] for index, raw in enumerate((first, second), start=2)]
            self.assertEqual(duplicate_rooms(spaces)[0]["code"], "E11")

    def test_zone_capacity_is_checked_by_pms_and_room_overlap_still_blocks(self):
        for is_zone in (True, False):
            with self.subTest(is_zone=is_zone):
                overrides = {} if is_zone else {"room_type": "Room", "package_type": "Price/room"}
                importer, booking, ready = self.booking_context([row(**overrides)])
                importer.client.items.return_value = [{
                    "id": "other-booking", "startTime": booking["start"].isoformat(),
                    "endTime": booking["end"].isoformat(),
                    "zoneIds": ["existing-zone"], "roomIds": ["existing-zone"],
                }]
                overlap = importer.overlapping_booking(booking, ready)
                if is_zone:
                    self.assertIsNone(overlap)
                    importer.client.items.assert_not_called()
                else:
                    self.assertEqual(overlap["code"], "E13")

    def test_zone_booking_reuse_requires_matching_lots_and_areas(self):
        importer, booking, ready = self.booking_context([row(), row(lot_name="Lot 02", area=10)])
        existing = {
            "id": "existing-booking", "zoneIds": ["existing-zone"],
            "startTime": booking["start"].isoformat(), "endTime": booking["end"].isoformat(),
            "areaLots": [
                {"zoneId": "existing-zone", "name": "Lot 02", "leasedArea": 10},
                {"zoneId": "existing-zone", "name": "Lot 01", "leasedArea": 25.5},
            ],
        }
        importer.client.items.return_value = [existing]
        self.assertEqual(importer.find_bookings(booking, ready), [existing])
        self.assertIn("areaLots { zoneId name leasedArea }", importer.client.items.call_args.args[3])
        existing["areaLots"][0]["name"] = "Different lot"
        self.assertEqual(importer.find_bookings(booking, ready), [])
        existing["areaLots"][0]["name"] = "Lot 02"
        existing["areaLots"][0]["leasedArea"] = 11
        self.assertEqual(importer.find_bookings(booking, ready), [])

    def test_different_floors_or_punctuation_do_not_collide_as_duplicate_rooms(self):
        rows = [
            row(
                building="ARTEMIS", floor="Tầng S", room="Tầng S (Welly)",
                room_type="Room", package_type="Price/room", area=1458, lot_name=None,
                rent=163752600, name="CÔNG TY CP WELLY FITNESS", tax="0109958217",
                email="manh.do@wellycorp.com", start="19/05/2022", end="18-05-2032",
                cycle="Mỗi 3 tháng", monthly_calc="Calendar",
            ),
            row(
                building="ARTEMIS", floor="Tầng S+", room="Tầng S+ (Welly)",
                room_type="Room", package_type="Price/room", area=972, lot_name=None,
                rent=245628900, name="CÔNG TY CP WELLY FITNESS", tax="0109958217",
                email="manh.do@wellycorp.com", start="19/05/2022", end="18-05-2032",
                cycle="Mỗi 3 tháng", monthly_calc="Calendar",
            ),
        ]
        spaces = [read_row(index, raw)[0] for index, raw in enumerate(rows, start=2)]
        self.assertEqual(duplicate_rooms(spaces), [])

        same_room_name_diff_floors = [
            row(floor="Tầng 1", room="Phòng A", room_type="Room", package_type="Price/room", lot_name=None),
            row(floor="Tầng 2", room="Phòng A", room_type="Room", package_type="Price/room", lot_name=None),
        ]
        diff_floor_spaces = [
            read_row(index, raw)[0] for index, raw in enumerate(same_room_name_diff_floors, start=2)
        ]
        self.assertEqual(duplicate_rooms(diff_floor_spaces), [])

        workbook = openpyxl.load_workbook(BytesIO(build_template()))
        for raw in rows:
            workbook.active.append([raw[key] for key, _label in COLUMNS])
        with TemporaryDirectory() as directory:
            path = Path(directory) / "welly.xlsx"
            workbook.save(path)
            preview = preview_workbook(path)
        self.assertEqual(preview["errors"], [])
        self.assertEqual(preview["error"], "")
        rooms = [call["input"] for call in preview["calls"] if call["mutation"] == "createRoom"]
        self.assertEqual(len(rooms), 2)
        bookings = [call["input"] for call in preview["calls"] if call["mutation"] == "createBooking"]
        self.assertEqual(len(bookings), 1)
        self.assertEqual(len(bookings[0]["rooms"]), 2)


if __name__ == "__main__":
    unittest.main()
