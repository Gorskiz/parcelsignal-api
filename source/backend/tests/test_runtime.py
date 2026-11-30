from __future__ import annotations

import json

import httpx
import pytest

from parcelsignal_ingest import api, cli
from parcelsignal_ingest.runtime import ensure_runtime_indexes, runtime_status


def test_runtime_indexes_are_idempotent_and_report_status(pg) -> None:
    with pg.connect() as con:
        con.execute(
            "CREATE TABLE hrm_issued_building_permits ("
            "permit_number text, pid text, issued_date text, status text, updated_at text)"
        )
    pg.seed(
        "cross_source_records",
        [
            {
                "dataset_id": "hrm_issued_building_permits",
                "record_key": "record-1",
                "attributes_json": (
                    '{"Permit_Number":"BP-1","Date_of_Permit_Issuance":"2026-01-01",'
                    '"Net_New_Units":120,"Estimated_Project_Value":5000000,"Permit_Status":"Issued"}'
                ),
                "checksum_sha256": "checksum",
                "fetched_at": "2026-05-09T12:00:00+00:00",
                "updated_at": "2026-05-09T12:00:00+00:00",
            }
        ],
    )

    first = ensure_runtime_indexes()
    second = ensure_runtime_indexes()
    status = runtime_status()

    assert first["errors"] == []
    assert second["errors"] == []
    created = {item["index"] for item in first["created_or_verified"]}
    assert "idx_property_intelligence_pid" in created
    assert "idx_cross_source_records_hrm_units" in created
    assert "idx_hrm_issued_building_permits_permit_number" in created
    assert status["tables"]["cross_source_records"]["row_count"] == 1
    assert "idx_cross_source_records_hrm_units" in status["key_indexes"]["cross_source_records"]["present"]
    assert status["source_modes"]["development_permits"] == "postgres"


@pytest.mark.asyncio
async def test_runtime_status_endpoint_is_postgres_without_secrets(pg, monkeypatch) -> None:
    pg.seed("property_intelligence", [{"aan": "aan-1"}])
    monkeypatch.setenv("DEEPSEEK_API_KEY", "do-not-leak")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://testserver") as client:
        response = await client.get("/api/runtime/status")

    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "postgres"
    assert payload["database"]["ready"] is True
    assert payload["tables"]["property_intelligence"]["row_count"] == 1
    assert "do-not-leak" not in json.dumps(payload)


def test_runtime_indexes_cli_prints_json(pg, capsys) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["runtime-indexes"])
    args.func(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["errors"] == []
    assert payload["status"]["tables"]["property_intelligence"]["available"] is True
