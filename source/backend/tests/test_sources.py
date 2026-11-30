from parcelsignal_ingest.sources import DISCLAIMER_TEXT, HRM_OPEN_DATA, PVSC, source_attribution_payload


def test_disclaimer_contains_required_positioning() -> None:
    text = DISCLAIMER_TEXT.lower()

    assert "do not endorse" in text
    assert "verify" in text
    assert "official source of record" in text
    assert "incorrect" in text


def test_public_source_payload_includes_pvsc_and_hrm_attribution() -> None:
    payload = source_attribution_payload()
    sources = {source["source_id"]: source for source in payload["sources"]}  # type: ignore[index]

    assert PVSC.source_id in sources
    assert HRM_OPEN_DATA.source_id in sources
    assert "Property Valuation Services Corporation" in sources[PVSC.source_id]["attribution"]
    assert "Halifax Regional Municipality" in sources[HRM_OPEN_DATA.source_id]["attribution"]
