"""Bind a retained flat GetIndex Type5 receipt using the qualified wire decoder."""

from datetime import date, timedelta

from market_data_foundation.canonical.model import digest, require
from market_data_foundation.historical.lineage_stock_weekly_wire import (
    exact_time,
    postgres_receipt_time,
)
from market_data_foundation.historical.lineage_stock_wire import (
    decode_daily_receipt,
    wire_row_selector,
)

REQUEST_FIELDS = (
    "operation",
    "market",
    "code",
    "period",
    "start",
    "count",
    "requested_at",
    "received_at",
    "success",
    "request_wire_writes",
)
VALUES = ("open", "high", "low", "close", "volume", "amount")


def validate_request(capture, row, extra):
    """Validate persisted request identity and clocks without accessing a file."""
    require(
        capture["success"] is True
        and capture["operation"] == "GetIndex"
        and type(capture["market"]) is int
        and capture["market"] == 1
        and capture["code"] == row["quote_code"]
        and type(capture["period"]) is int
        and capture["period"] == 5
        and type(capture["start"]) is int
        and capture["start"] == extra["source_request_offset"]
        and type(capture["count"]) is int
        and capture["count"] == extra["source_count"]
        and type(capture["request_wire_writes"]) is int
        and capture["request_wire_writes"] == 1,
        "board_weekly_request_identity",
    )
    require(
        capture["received_at"] == row["received_at_raw"] == extra["received_at"]
        and postgres_receipt_time(capture["received_at"]) == row["received_at"]
        and exact_time(capture["requested_at"])
        <= exact_time(capture["received_at"])
        <= exact_time(row["first_available_at"].isoformat()),
        "board_weekly_receipt_clock_mismatch",
    )


def bind_capture(capture, chunk, row, extra, request):
    """No inference from the client's DATE or the SDK's fixed 15:00 label."""
    require(
        all(
            type(capture[k]) is type(request[k]) and capture[k] == request[k]
            for k in REQUEST_FIELDS
        ),
        "board_weekly_persisted_request_mismatch",
    )
    validate_request(capture, row, extra)
    require(
        tuple(row["native_" + kind + "_unit"] for kind in ("price", "volume", "amount"))
        == ("0.001 index point", "lot", "0.001 CNY"),
        "board_weekly_native_units_mismatch",
    )
    native = dict(
        capture,
        request={
            k: capture[k] for k in ("operation", "market", "period", "start", "count")
        },
    )
    native["request"]["code"] = row["quote_code"][2:]
    decoded = decode_daily_receipt(native, index=True, expected_period=5)
    projected = capture["source_projection"]
    require(
        type(projected["Count"]) is int
        and all(
            type(r[k]) is int
            for r in projected["List"] or []
            for k in ("Last", "UpCount", "DownCount")
        ),
        "board_weekly_native_projection_invalid",
    )
    days = [date.fromisoformat(r["value"]["Time"][:10]) for r in decoded]
    require(len(set(days)) == len(days), "board_weekly_duplicate_native_day")
    indices = [
        i
        for i, day in enumerate(days)
        if row["week_start"] <= day < row["week_start"] + timedelta(days=7)
    ]
    require(len(indices) == 1, "board_weekly_native_week_missing_or_ambiguous")
    index = indices[0]
    value = decoded[index]["value"]
    require(
        days[index] == row["source_native_day"]
        and all(
            type(row[k + "_native"]) is int and value[k.title()] == row[k + "_native"]
            for k in VALUES
        ),
        "board_weekly_native_row_mismatch",
    )
    # Reconstruct exactly the already decoded native bytes, including delta
    # encodings and the index-specific advance/decline tail.
    day_bytes = int(days[index].strftime("%Y%m%d")).to_bytes(4, "little")
    record = day_bytes + bytes.fromhex(
        "".join(decoded[index]["deltas"]) + decoded[index]["tail"]
    )
    return dict(
        native_row_index=index,
        json_pointer=f"/source_projection/List/{index}",
        native_record_sha256=digest(record),
        requested_at_raw=capture["requested_at"],
        received_at_raw=capture["received_at"],
        request={k: capture[k] for k in REQUEST_FIELDS},
        wire=wire_row_selector(native, chunk, decoded, index),
    )
