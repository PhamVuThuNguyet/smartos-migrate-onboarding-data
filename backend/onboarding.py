"""Read and validate the onboarding Excel template."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

import openpyxl

# Template columns, in order. A header matches when it starts with the label; `*` is ignored.
COLUMNS = (
    ("building", "Toà nhà"),
    ("floor", "Tầng"),
    ("room", "Khu vực/phòng"),
    ("room_type", "Room Type"),
    ("package_type", "Package Type"),
    ("area", "Diện tích (m2)"),
    ("lot_name", "Lot name"),
    ("service", "Dịch vụ cung cấp"),
    ("rent", "Đơn giá cho thuê/tháng"),
    ("fee", "Đơn giá phí dịch vụ mặc định/tháng"),
    ("currency", "Đơn vị tiền tệ"),
    ("fx", "Tỷ giá"),
    ("name", "Tên khách hàng"),
    ("tax", "MST"),
    ("email", "Email"),
    ("start", "Ngày bắt đầu"),
    ("end", "Ngày kết thúc"),
    ("deposit", "Tiền cọc"),
    ("cycle", "Kỳ thanh toán"),
    ("monthly_calc", "Cách tính chu kỳ"),
    ("contract_no", "Số hợp đồng"),
    ("template", "Mẫu hợp đồng"),
    ("note", "Ghi chú đặt chỗ"),
    ("main", "Đặt chỗ chính"),
)
LABELS = dict(COLUMNS)
REQUIRED = ("building", "room", "room_type", "package_type", "area", "service", "rent")
# Rows of one booking must agree on these columns (E12).
BOOKING_FIELDS = ("email", "fx", "deposit", "contract_no", "template", "note", "main")
HEADER_SCAN_ROWS = 10
HEADER_SCAN_COLUMNS = 60
TRUE_FLAGS = {"co", "x", "true", "yes", "1"}
FALSE_FLAGS = {"", "khong", "false", "no", "0"}

ROOM_TYPE_ROOM = "Room"
ROOM_TYPE_ZONE = "Zone"
PRICE_TYPE_PER_ROOM = "PER_ROOM"
PRICE_TYPE_PER_PERSON = "PER_PERSON"
PRICE_TYPE_PER_SQUARE_METER = "PER_SQUARE_METER"
# Excel display labels → GraphQL enum (via slug keys).
PACKAGE_TYPE_BY_SLUG = {
    "price-room": PRICE_TYPE_PER_ROOM,
    "gia-phong": PRICE_TYPE_PER_ROOM,
    "price-person": PRICE_TYPE_PER_PERSON,
    "gia-nguoi": PRICE_TYPE_PER_PERSON,
    "price-m2": PRICE_TYPE_PER_SQUARE_METER,
    "price-m-2": PRICE_TYPE_PER_SQUARE_METER,
    "gia-m2": PRICE_TYPE_PER_SQUARE_METER,
    "gia-m-2": PRICE_TYPE_PER_SQUARE_METER,
}
PACKAGE_TYPE_FOR_ROOM = (PRICE_TYPE_PER_ROOM, PRICE_TYPE_PER_PERSON)
PACKAGE_TYPE_FOR_ZONE = (PRICE_TYPE_PER_SQUARE_METER,)
PACKAGE_TYPE_LABEL = {
    PRICE_TYPE_PER_ROOM: "Price/room",
    PRICE_TYPE_PER_PERSON: "Price/person",
    PRICE_TYPE_PER_SQUARE_METER: "Price/m2",
}


def normalize_price_type(value) -> str:
    return str(value or PRICE_TYPE_PER_ROOM).strip().upper().replace("-", "_")


def space_people(space: dict) -> int:
    """People count for Price/person. Excel has no people column → capacity from area."""
    capacity = space.get("capacity")
    if isinstance(capacity, (int, float)) and not isinstance(capacity, bool) and capacity > 0:
        return max(1, int(round(float(capacity))))
    area = space.get("area")
    if isinstance(area, (int, float)) and not isinstance(area, bool) and area >= 0:
        return max(1, int(round(float(area) / 10)))
    return 1


def space_unit_price(space: dict) -> float:
    """Catalog / package unit rate from Excel Đơn giá (per room, per person, or per m2)."""
    return float(space.get("rent") or 0)


def space_monthly_amount(space: dict) -> float:
    """Monthly line total for booking/invoice from Package Type."""
    unit = space_unit_price(space)
    price_type = normalize_price_type(space.get("price_type"))
    if price_type == PRICE_TYPE_PER_SQUARE_METER:
        return unit * float(space.get("area") or 0)
    if price_type == PRICE_TYPE_PER_PERSON:
        return unit * space_people(space)
    return unit


def blank(value) -> bool:
    return value is None or str(value).strip() == ""


def text(value) -> str | None:
    if blank(value):
        return None
    return re.sub(r"\s+", " ", str(value)).strip()


def slug(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.replace("đ", "d").replace("Đ", "d")
    raw = re.sub(r"[^a-z0-9]+", "-", folded.lower()).strip("-")
    return raw or "unknown"


def issue(code: str, message: str, row: int | None = None, column: str | None = None) -> dict:
    return {"code": code, "row": row, "column": column, "message": message}


def parse_number(value) -> float | None:
    if blank(value) or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if isinstance(value, float) and math.isnan(value):
            return None
        return float(value)
    compact = str(value).strip().replace(" ", "")
    if "," in compact and "." in compact:
        compact = compact.replace(",", "")
    elif re.fullmatch(r"\d{1,3}(,\d{3})+", compact):
        compact = compact.replace(",", "")
    elif "," in compact:
        compact = compact.replace(",", ".")
    try:
        return float(compact)
    except ValueError:
        return None


def parse_date(value) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = text(value) or ""
    for pattern in ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, pattern).date()
        except ValueError:
            continue
    return None


def parse_currency(value) -> str | None:
    return {"vnd": "VND", "usd": "USD"}.get(slug(str(value or "")))


def parse_flag(value) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    key = slug(str(value or "")) if not blank(value) else ""
    if key in TRUE_FLAGS:
        return True
    if key in FALSE_FLAGS:
        return False
    return None


def parse_cycle(value) -> tuple[str, int | None] | None:
    """Return ("months", n) or ("full", None). None when the cell is not a known cycle."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return ("months", int(value)) if value > 0 and float(value).is_integer() else None
    raw = (text(value) or "").lower()
    if not raw:
        return None
    folded = slug(raw)
    tokens = set(folded.split("-"))
    if "toan" in tokens and "bo" in tokens:
        return "full", None
    match = re.search(r"\d+", raw)
    count = int(match.group()) if match else 1
    if count <= 0:
        return None
    if "nua" in tokens and "nam" in tokens:
        return "months", 6 * count
    if "quy" in tokens:
        return "months", 3 * count
    if "nam" in tokens:
        return "months", 12 * count
    if "thang" in tokens or re.fullmatch(r"\d+", raw.strip()):
        return "months", count
    return None


def parse_monthly_calc(value) -> str | None:
    """Return Calendar or Cycle. None when blank; '' sentinel not used — unknown → Falsey via caller."""
    if blank(value):
        return None
    key = slug(str(value))
    if key in {"calendar", "lich", "lich-thang"}:
        return "Calendar"
    if key in {"cycle", "chu-ky"}:
        return "Cycle"
    return ""


def parse_room_type(value) -> str | None:
    """Return Room or Zone. None when blank; '' when unknown."""
    if blank(value):
        return None
    key = slug(str(value))
    if key in {"room", "phong"}:
        return ROOM_TYPE_ROOM
    if key in {"zone", "khu-vuc", "area"}:
        return ROOM_TYPE_ZONE
    return ""


def parse_package_type(value) -> str | None:
    """Return GraphQL priceType enum. None when blank; '' when unknown."""
    if blank(value):
        return None
    return PACKAGE_TYPE_BY_SLUG.get(slug(str(value)), "")


def split_emails(value) -> list[str]:
    if blank(value):
        return []
    emails = []
    seen = set()
    for part in re.split(r"[;/,\n]+", str(value)):
        email = part.strip().lower()
        if "@" not in email or email in seen:
            continue
        seen.add(email)
        emails.append(email)
    return emails


def is_valid_email(value: str) -> bool:
    return bool(
        re.fullmatch(
            r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
            r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+",
            (value or "").strip(),
            flags=re.I,
        )
    )


def norm_tax(value) -> str | None:
    if blank(value) or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if value.is_integer():
            value = int(value)
    if isinstance(value, int):
        return str(value)
    compact = re.sub(r"\s+", "", str(value).strip())
    if re.fullmatch(r"\d+\.0+", compact):
        compact = compact.split(".", 1)[0]
    return compact or None


def looks_like_company(name: str | None) -> bool:
    """True when the name looks like a legal entity, even if the tax-code cell is empty."""
    if not name:
        return False
    key = slug(name)
    tokens = set(key.split("-"))
    if tokens & {"cty", "ctcp", "tnhh", "ltd", "jsc", "corp", "bank", "company"}:
        return True
    phrases = (
        "cong-ty",
        "co-phan",
        "ngan-hang",
        "tap-doan",
        "chi-nhanh",
        "doanh-nghiep",
        "co-ltd",
    )
    return any(phrase in key for phrase in phrases)


def header_matches(value, label: str) -> bool:
    if blank(value):
        return False
    found = slug(str(value).replace("*", ""))
    expected = slug(label)
    return found == expected or found.startswith(expected + "-")


def locate_header(workbook):
    """The sheet and header row that match the most template labels."""
    best = (0, workbook.worksheets[0], 1)
    for sheet in workbook.worksheets:
        last_column = min(sheet.max_column or 1, HEADER_SCAN_COLUMNS)
        for row in range(1, min(sheet.max_row or 1, HEADER_SCAN_ROWS) + 1):
            cells = [sheet.cell(row, column).value for column in range(1, last_column + 1)]
            hits = sum(1 for _key, label in COLUMNS if any(header_matches(cell, label) for cell in cells))
            if hits > best[0]:
                best = (hits, sheet, row)
    return best[1], best[2]


def first_template_column(sheet, header_row: int) -> int:
    first_column = 1
    while first_column < HEADER_SCAN_COLUMNS and blank(sheet.cell(header_row, first_column).value):
        first_column += 1
    return first_column


def check_file(sheet, header_row: int) -> tuple[int, list[dict]]:
    """E02 for each template column out of place, E03 for each merged range. Returns the first column."""
    errors = []
    first_column = first_template_column(sheet, header_row)
    for offset, (_key, label) in enumerate(COLUMNS):
        cell = sheet.cell(header_row, first_column + offset)
        if header_matches(cell.value, label):
            continue
        found = text(cell.value)
        where = f'ô {cell.coordinate} đang là "{found}"' if found else f"ô {cell.coordinate} đang trống"
        errors.append(issue("E02", f'Cột "{label}" không đúng mẫu ({where})', column=label))
    for merged in sheet.merged_cells.ranges:
        if merged.max_row >= header_row:
            errors.append(issue("E03", f"Ô {merged.coord} đang bị merge, vui lòng bỏ merge"))
    return first_column, errors


def read_row(number: int, raw: dict) -> tuple[dict, list[dict]]:
    errors: list[dict] = []

    def fail(code: str, key: str, message: str):
        errors.append(issue(code, message, number, LABELS[key]))

    for key in REQUIRED:
        if blank(raw[key]):
            fail("E04", key, f'Dòng {number}: cột "{LABELS[key]}" bắt buộc nhập')

    area = parse_number(raw["area"])
    if not blank(raw["area"]) and (area is None or not math.isfinite(area) or area < 0):
        fail("E05", "area", f"Dòng {number}: Diện tích phải là số không âm (PMS cho phép 0)")
    rent = parse_number(raw["rent"])
    if not blank(raw["rent"]) and not (rent and rent > 0):
        fail("E14", "rent", f'Dòng {number}: cột "{LABELS["rent"]}" phải là số lớn hơn 0')
    fee_text = (text(raw["fee"]) or "").lower()
    fee = 0.0 if not fee_text or "không" in fee_text else parse_number(raw["fee"])
    if fee is None or fee < 0:
        fail("E14", "fee", f'Dòng {number}: cột "{LABELS["fee"]}" phải là số không âm')

    room_type = parse_room_type(raw["room_type"])
    if not blank(raw["room_type"]) and room_type == "":
        fail("E14", "room_type", f'Dòng {number}: cột "Room Type" chỉ nhận Room hoặc Zone')
    package_type = parse_package_type(raw["package_type"])
    if not blank(raw["package_type"]) and package_type == "":
        fail(
            "E14",
            "package_type",
            f'Dòng {number}: cột "Package Type" chỉ nhận Price/room, Price/person hoặc Price/m2',
        )
    if room_type == ROOM_TYPE_ROOM and package_type and package_type not in PACKAGE_TYPE_FOR_ROOM:
        fail(
            "E14",
            "package_type",
            f'Dòng {number}: Room Type là Room thì Package Type chỉ nhận Price/room hoặc Price/person',
        )
    if room_type == ROOM_TYPE_ZONE and package_type and package_type not in PACKAGE_TYPE_FOR_ZONE:
        fail(
            "E14",
            "package_type",
            f'Dòng {number}: Room Type là Zone thì Package Type chỉ nhận Price/m2',
        )
    if room_type == ROOM_TYPE_ZONE and area is not None and area <= 0:
        fail("E05", "area", f"Dòng {number}: Zone (Price/m2) cần Diện tích (m2) lớn hơn 0")

    currency = parse_currency(raw["currency"])
    fx = parse_number(raw["fx"])
    if currency is None:
        fail("E06", "currency", f"Dòng {number}: Đơn vị tiền tệ chỉ nhận VNĐ hoặc USD")
    elif currency == "USD" and not (fx and fx > 0):
        fail("E07", "fx", f"Dòng {number}: Tỷ giá bắt buộc khi tiền tệ là USD")
    elif currency == "VND" and not blank(raw["fx"]):
        fail("E08", "fx", f"Dòng {number}: Tỷ giá phải để trống khi tiền tệ là VNĐ")

    capacity = max(1, round(float(area) / 10)) if area is not None and math.isfinite(area) else 1
    space = {
        "row": number,
        "building": text(raw["building"]),
        "floor": text(raw["floor"]) or "Không rõ tầng",
        "room": text(raw["room"]),
        "room_type": room_type,
        "is_zone": room_type == ROOM_TYPE_ZONE,
        "package_type": package_type,
        "price_type": package_type,
        "area": area,
        "lot_name": text(raw["lot_name"]),
        "capacity": capacity,
        "service": text(raw["service"]),
        "rent": rent,
        "fee": fee or 0.0,
        "currency": currency,
        "fx": fx if currency == "USD" else None,
        "name": text(raw["name"]),
    }
    if not space["name"]:
        return space, errors

    name = space["name"]
    if room_type == ROOM_TYPE_ZONE and not space["lot_name"]:
        fail("E04", "lot_name", f'Dòng {number}: cột "Lot name" bắt buộc khi tạo booking Zone')
    if room_type == ROOM_TYPE_ZONE:
        if space["lot_name"] and len(space["lot_name"]) > 255:
            fail("E14", "lot_name", f'Dòng {number}: Lot name không được dài hơn 255 ký tự')
        if area is not None and math.isfinite(area) and area != round(area, 2):
            fail("E05", "area", f'Dòng {number}: diện tích thuê Zone chỉ được có tối đa 2 chữ số thập phân')
    missing = [key for key in ("start", "end", "cycle", "monthly_calc") if blank(raw[key])]
    if missing:
        columns = ", ".join(f'"{LABELS[key]}"' for key in missing)
        fail("E09", missing[0], f'Dòng {number}: thiếu thông tin thuê của khách "{name}" (cột {columns})')
    start = parse_date(raw["start"])
    end = parse_date(raw["end"])
    for key, value in (("start", start), ("end", end)):
        if not blank(raw[key]) and value is None:
            fail("E10", key, f'Dòng {number}: cột "{LABELS[key]}" sai định dạng ngày')
    if start and end and end <= start:
        fail("E10", "end", f"Dòng {number}: ngày kết thúc phải sau ngày bắt đầu")
    cycle = parse_cycle(raw["cycle"])
    if not blank(raw["cycle"]) and cycle is None:
        fail(
            "E14",
            "cycle",
            f'Dòng {number}: cột "Kỳ thanh toán" không đọc được, dùng Hàng tháng, 3 tháng, Hàng quý, '
            "2 quý, nửa năm, Hàng năm hoặc Đã thanh toán toàn bộ",
        )
    monthly_calc = parse_monthly_calc(raw["monthly_calc"])
    if not blank(raw["monthly_calc"]) and monthly_calc == "":
        fail(
            "E14",
            "monthly_calc",
            f'Dòng {number}: cột "Cách tính chu kỳ" chỉ nhận Calendar hoặc Cycle',
        )
    deposit = 0.0 if blank(raw["deposit"]) else parse_number(raw["deposit"])
    if deposit is None or deposit < 0:
        fail("E14", "deposit", f'Dòng {number}: cột "Tiền cọc" phải là số không âm')
    main = parse_flag(raw["main"])
    if main is None:
        fail("E14", "main", f'Dòng {number}: cột "Đặt chỗ chính" chỉ nhận "Có" hoặc để trống')

    space.update({
        "tax": norm_tax(raw["tax"]),
        "email": split_emails(raw["email"]),
        "start": start,
        "end": end,
        "cycle": cycle,
        "monthly_calc": monthly_calc or "Cycle",
        "deposit": deposit or 0.0,
        "contract_no": text(raw["contract_no"]),
        "template": text(raw["template"]),
        "note": text(raw["note"]),
        "main": bool(main),
    })
    return space, errors


def booking_ranges_overlap(left: dict, right: dict) -> bool:
    """True when both rows have dates and intervals overlap (edge-touch is OK)."""
    start_a, end_a = left.get("start"), left.get("end")
    start_b, end_b = right.get("start"), right.get("end")
    if not start_a or not end_a or not start_b or not end_b:
        return False
    return start_a < end_b and end_a > start_b


def _room_identity(value: str | None) -> str:
    """Case/accent/whitespace-folded key that preserves punctuation like '+'."""
    if not value:
        return ""
    folded = unicodedata.normalize("NFKD", value)
    folded = "".join(ch for ch in folded if not unicodedata.combining(ch))
    folded = folded.replace("đ", "d").replace("Đ", "d")
    return re.sub(r"\s+", " ", folded).strip().lower()


def duplicate_rooms(spaces: list[dict]) -> list[dict]:
    """E11: same room on one floor of one building with overlapping booking dates.

    Different lots in one Zone can be rented concurrently; PMS validates available area.
    Same room on multiple rows is allowed when date ranges do not overlap
    (or when a row has no booking dates — room-only rows).
    """
    errors = []
    by_room: dict[tuple[str, str, str], list[dict]] = {}
    for space in spaces:
        if not space["building"] or not space["room"]:
            continue
        key = (
            _room_identity(space["building"]),
            _room_identity(space.get("floor")),
            _room_identity(space["room"]),
        )
        by_room.setdefault(key, []).append(space)

    for rows in by_room.values():
        if len(rows) < 2:
            continue
        for index, current in enumerate(rows):
            for other in rows[index + 1 :]:
                if (
                    current.get("is_zone") and other.get("is_zone")
                    and current.get("lot_name") != other.get("lot_name")
                ):
                    continue
                if not booking_ranges_overlap(current, other):
                    continue
                errors.append(issue(
                    "E11",
                    f'Dòng {current["row"]}: phòng "{current["room"]}" trùng thời gian thuê với dòng {other["row"]} '
                    f'({other["start"].isoformat()} → {other["end"].isoformat()})',
                    current["row"],
                    LABELS["room"],
                ))
    return errors


def customer_of(space: dict) -> tuple[str, str | None]:
    return slug(space["name"]), space["tax"]


def group_bookings(spaces: list[dict]) -> tuple[list[dict], list[dict]]:
    """One booking per customer, dates, building, cycle, monthly calc, currency, and Room/Zone."""
    groups: dict[tuple, list[dict]] = {}
    for space in spaces:
        if not space["name"]:
            continue
        key = (
            slug(space["building"]),
            *customer_of(space),
            space["start"],
            space["end"],
            space["cycle"],
            space.get("monthly_calc") or "Cycle",
            space["currency"],
            bool(space.get("is_zone")),
        )
        groups.setdefault(key, []).append(space)

    errors = []
    bookings = []
    for members in groups.values():
        first = members[0]
        for space in members[1:]:
            different = [LABELS[key] for key in BOOKING_FIELDS if space[key] != first[key]]
            if different:
                columns = ", ".join(f'"{label}"' for label in different)
                errors.append(issue(
                    "E12",
                    f'Dòng {space["row"]}: thông tin Booking không khớp với dòng {first["row"]} (cột {columns})',
                    space["row"],
                    different[0],
                ))
        bookings.append({
            "rows": [space["row"] for space in members],
            "building": first["building"],
            "service": " + ".join(dict.fromkeys(space["service"] for space in members)),
            "name": first["name"],
            "tax": first["tax"],
            "emails": first["email"],
            "start": first["start"],
            "end": first["end"],
            "cycle": first["cycle"],
            "monthly_calc": first.get("monthly_calc") or "Cycle",
            "currency": first["currency"],
            "fx": first["fx"],
            "deposit": first["deposit"],
            "contract_no": first["contract_no"],
            "template": first["template"],
            "note": first["note"],
            "main": first["main"],
            "is_zone": bool(first.get("is_zone")),
            "spaces": members,
        })

    mains: dict[tuple, int] = {}
    for booking in bookings:
        if not booking["main"]:
            continue
        customer = customer_of(booking["spaces"][0])
        if customer in mains:
            row = booking["rows"][0]
            errors.append(issue(
                "E12",
                f'Dòng {row}: khách "{booking["name"]}" có nhiều hơn một Đặt chỗ chính (dòng {mains[customer]})',
                row,
                LABELS["main"],
            ))
        else:
            mains[customer] = booking["rows"][0]
    return bookings, errors


def build_error_report(path, issues: list[dict]) -> bytes:
    """Copy the uploaded workbook and write a Lỗi column on each failing row."""
    from io import BytesIO

    workbook = openpyxl.load_workbook(path)
    sheet, header_row = locate_header(workbook)
    first_column = first_template_column(sheet, header_row)
    error_column = first_column + len(COLUMNS)
    header = sheet.cell(header_row, error_column)
    if blank(header.value) or not header_matches(header.value, "Lỗi"):
        header.value = "Lỗi"
    by_row: dict[int, list[str]] = {}
    extras: list[dict] = []
    for item in issues:
        row = item.get("row")
        code = item.get("code") or ""
        column = item.get("column") or ""
        message = item.get("message") or ""
        line = f"{code}: {message}" if not column else f"{code} ({column}): {message}"
        if isinstance(row, int) and row > 0:
            by_row.setdefault(row, []).append(line)
        else:
            extras.append(item)
    for row, lines in by_row.items():
        cell = sheet.cell(row, error_column)
        previous = text(cell.value)
        joined = "; ".join(lines)
        cell.value = f"{previous}; {joined}" if previous else joined
    if extras:
        extra_sheet = workbook.create_sheet("Loi khong gan dong")
        extra_sheet.append(["Mã lỗi", "Cột", "Thông báo"])
        for item in extras:
            extra_sheet.append([item.get("code") or "", item.get("column") or "", item.get("message") or ""])
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def build_template() -> bytes:
    """Downloadable template using the same columns as the Excel reader."""
    from io import BytesIO

    from openpyxl.comments import Comment
    from openpyxl.styles import Font, PatternFill

    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Onboarding"
    sheet.append([label + (" *" if key in REQUIRED else "") for key, label in COLUMNS])
    sheet.freeze_panes = "A2"
    for cell, (key, _label) in zip(sheet[1], COLUMNS):
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DBEAFE")
        sheet.column_dimensions[cell.column_letter].width = max(18, len(str(cell.value)) + 2)
        if key == "lot_name":
            cell.comment = Comment(
                "Bắt buộc khi tạo booking Zone. Để trống với Room hoặc dòng chỉ tạo khu vực/phòng.",
                "SmartOS",
            )
        elif key == "area":
            cell.comment = Comment(
                "Diện tích khi tạo room; đồng thời là Rental area khi tạo booking Zone "
                "(lớn hơn 0, tối đa 2 chữ số thập phân).",
                "SmartOS",
            )
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def read_onboarding(path: Path) -> dict:
    """Return the as-of date, file and row errors, every room row, and the bookings."""
    as_of = date.today()
    result = {"asOf": as_of, "errors": [], "spaces": [], "bookings": []}
    try:
        workbook = openpyxl.load_workbook(path, data_only=True)
    except Exception:
        result["errors"] = [issue("E01", "File không đúng định dạng .xlsx")]
        return result
    sheet, header_row = locate_header(workbook)
    first_column, file_errors = check_file(sheet, header_row)
    if file_errors:
        result["errors"] = file_errors
        return result

    every_space = []
    spaces = []
    errors = []
    for number in range(header_row + 1, (sheet.max_row or header_row) + 1):
        raw = {
            key: sheet.cell(number, first_column + offset).value
            for offset, (key, _label) in enumerate(COLUMNS)
        }
        if all(blank(value) for value in raw.values()):
            continue
        space, row_errors = read_row(number, raw)
        errors.extend(row_errors)
        every_space.append(space)
        if not row_errors:
            spaces.append(space)
    errors.extend(duplicate_rooms(every_space))
    bookings, booking_errors = group_bookings(spaces)
    errors.extend(booking_errors)
    errors.sort(key=lambda item: (item["row"] or 0, item["code"]))
    result.update({"errors": errors, "spaces": spaces, "bookings": bookings})
    return result
