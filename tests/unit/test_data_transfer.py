import csv
import io
import json
from unittest import mock

import pytest

from data_transfer import handler


def _row_for(table: str) -> dict[str, object]:
    return {column: f"value-{column}" for column in handler.TABLE_COLUMNS[table]}


def test_import_requires_exact_csv_envelope_fields():
    assert handler.CSV_HEADER == ("table_name", "row_json")


def test_import_row_rejects_unknown_table_and_mismatched_columns():
    with pytest.raises(ValueError, match="unsupported table"):
        handler._validate_import_row("arbitrary_table", "{}", 2)

    row = _row_for("hospitals")
    row["unexpected"] = "value"
    with pytest.raises(ValueError, match="row columns"):
        handler._validate_import_row("hospitals", json.dumps(row), 2)


def test_import_row_requires_non_null_primary_keys():
    row = _row_for("hospitals")
    row["hospital_id"] = None
    with pytest.raises(ValueError, match="primary-key"):
        handler._validate_import_row("hospitals", json.dumps(row), 2)


def test_users_export_schema_excludes_password_hash_and_generated_column():
    assert "password_hash" not in handler.TABLE_COLUMNS["users"]
    assert "active_patient_slot" not in handler.TABLE_COLUMNS["appointments"]


def test_new_imported_user_is_inactive_and_requires_password_reset():
    row = _row_for("users")
    row["is_active"] = True
    cursor = mock.Mock()
    cursor.fetchone.return_value = None

    handler._upsert_row(cursor, "users", row)

    sql, parameters = cursor.execute.call_args.args
    assert sql.startswith("INSERT INTO `users`")
    assert "password_hash" in sql
    insert_columns = (
        handler.TABLE_COLUMNS["users"][:2]
        + ("password_hash",)
        + handler.TABLE_COLUMNS["users"][2:]
    )
    inserted_values = dict(zip(insert_columns, parameters))
    assert inserted_values["password_hash"] == handler.PASSWORD_HASH_PLACEHOLDER
    assert inserted_values["is_active"] is False


def test_existing_user_import_does_not_replace_password_hash():
    row = _row_for("users")
    cursor = mock.Mock()
    cursor.fetchone.return_value = {"user_id": row["user_id"]}

    handler._upsert_row(cursor, "users", row)

    sql, _ = cursor.execute.call_args.args
    assert sql.startswith("UPDATE `users`")
    assert "password_hash" not in sql


def test_non_user_import_uses_primary_key_guarded_idempotent_upsert():
    row = _row_for("hospitals")
    cursor = mock.Mock()
    cursor.fetchone.return_value = {"1": 1}

    handler._upsert_row(cursor, "hospitals", row)

    sql, _ = cursor.execute.call_args_list[0].args
    assert "ON DUPLICATE KEY UPDATE" in sql
    assert "IF(`hospital_id` <=> VALUES(`hospital_id`)" in sql
    assert cursor.execute.call_args_list[1].args[0].startswith(
        "SELECT 1 FROM `hospitals`"
    )


def test_non_user_import_rejects_conflict_on_another_unique_key():
    row = _row_for("hospitals")
    cursor = mock.Mock()
    cursor.fetchone.return_value = None

    with pytest.raises(ValueError, match="does not match the row primary key"):
        handler._upsert_row(cursor, "hospitals", row)


def test_preflight_validates_all_rows_and_table_dependency_order(tmp_path):
    path = tmp_path / "import.csv"
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(handler.CSV_HEADER)
        writer.writerow(("hospitals", json.dumps(_row_for("hospitals"))))
        writer.writerow(("users", json.dumps(_row_for("users"))))
    assert handler._preflight_csv(str(path)) == 2

    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(handler.CSV_HEADER)
        writer.writerow(("users", json.dumps(_row_for("users"))))
        writer.writerow(("hospitals", json.dumps(_row_for("hospitals"))))
    with pytest.raises(ValueError, match="dependency order"):
        handler._preflight_csv(str(path))


def test_import_applies_every_validated_csv_row(monkeypatch):
    rows = [_row_for("hospitals"), _row_for("hospitals")]
    rows[1]["hospital_id"] = "second-hospital"
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(handler.CSV_HEADER)
    for row in rows:
        writer.writerow(("hospitals", json.dumps(row)))

    s3 = mock.Mock()
    s3.get_object.return_value = {"Body": io.BytesIO(output.getvalue().encode("utf-8"))}
    monkeypatch.setattr(handler, "_s3_client", lambda: s3)

    cursor = mock.Mock()
    connection = mock.MagicMock()
    connection.cursor.return_value.__enter__.return_value = cursor
    connection_manager = mock.MagicMock()
    connection_manager.__enter__.return_value = connection
    transaction_manager = mock.MagicMock()
    transaction_manager.__enter__.return_value = connection
    monkeypatch.setattr(handler, "database_connection", lambda: connection_manager)
    monkeypatch.setattr(handler, "database_transaction", lambda: transaction_manager)
    monkeypatch.setattr(handler, "_validate_database_schema", mock.Mock())
    upsert = mock.Mock()
    monkeypatch.setattr(handler, "_upsert_row", upsert)

    assert handler._import_csv("transfer-bucket", "imports/hospitals.csv") == 2
    assert [call.args[2] for call in upsert.call_args_list] == rows
